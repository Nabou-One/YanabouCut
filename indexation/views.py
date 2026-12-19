import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import redirect, render

from .services import (
    clear_logs,
    cron_lock_age,
    enqueue_searches,
    get_job_status,
    is_running,
    load_queue_progress,
    load_site_json,
    load_status_file,
    queue_dirs,
    queue_overview,
    release_cron_lock,
    reset_job_state,
    start_all_queued_async,
    start_job_async,
    start_next_queued_async,
)
from indexation.drive import flush_pending_videos
from indexation.drive import load_state as drive_load_state
from indexation.drive import save_state as drive_save_state
from indexation.drive import send_to_drive


def _pending_videos():
    videos_dir = Path(settings.VIDEOS_DIR)
    if not videos_dir.exists():
        return []
    return sorted(videos_dir.glob("video_*.mp4"), key=lambda p: p.name)


def index(request):
    # POST : traite l'upload puis redirige (Post/Redirect/Get) pour que les
    # rechargements auto du journal (GET) ne re-envoient jamais le fichier,
    # ce qui relancait un nouveau traitement en boucle.
    if request.method == "POST":
        drive_state = drive_load_state()
        if drive_state.get("blocked"):
            # Tentative auto de debloquage : envoyer ce qui attendait
            sent, kept, problem = flush_pending_videos()
            if kept == 0:
                st = drive_load_state()
                st["blocked"] = False
                st["reason"] = ""
                drive_save_state(st)
                messages.success(request, f"Debloque : {sent} video(s) en attente envoyee(s). Vous pouvez relancer un JSON.")
            else:
                messages.error(request, f"Toujours bloque ({problem}). Liberez de l'espace sur Drive.")
            return redirect("home")
        json_files = request.FILES.getlist("json_files")
        if not json_files:
            messages.error(request, "Veuillez selectionner au moins un fichier JSON.")
        else:
            queued, errors = [], []
            for json_file in json_files:
                try:
                    raw = json_file.read().decode("utf-8")
                    data = json.loads(raw)
                    if not isinstance(data, dict) or not data:
                        raise ValueError("objet vide ou invalide")
                    searches = {str(k): str(v) for k, v in data.items() if str(v).strip()}
                    if not searches:
                        raise ValueError("aucune requete valide")
                    # Toujours en file + demarrage auto : tout s'enchaine seul,
                    # y compris les JSON deja en attente (pause 2-15s entre JSON).
                    fname = enqueue_searches(searches, original_name=json_file.name)
                    queued.append((json_file.name, fname, len(searches)))
                except Exception as e:
                    errors.append(f"{json_file.name} : {e}")
            if queued:
                clear_logs()
                total_searches = sum(n for _, _, n in queued)
                if start_all_queued_async():
                    messages.success(request, f"{len(queued)} fichier(s), {total_searches} recherche(s) : traitement lance, tout s'enchaine seul.")
                else:
                    messages.success(request, f"{len(queued)} fichier(s) mis en file ({total_searches} recherches). Prise en charge automatique a la suite.")
            for err in errors:
                messages.error(request, f"Fichier ignore - {err}")
        return redirect("home")

    site_json_path = Path(settings.SITE_JSON_PATH)
    state = load_site_json()
    counter = int(state.get("counter", 0))
    total = len(state.get("videos", []))
    json_available = site_json_path.exists()
    queue_mode = settings.PIPELINE_MODE == "queue"
    if queue_mode:
        # Le processus planifie est separe : on lit son journal via le fichier
        job = load_status_file()
    else:
        job = get_job_status()
    _, pending_dir, _ = queue_dirs()
    progress = load_queue_progress()
    queued_files = []
    for fpath in sorted(pending_dir.glob("*.json")):
        try:
            searches = json.loads(fpath.read_text(encoding="utf-8")).get("searches", {})
        except Exception:
            searches = {}
        done_keys = progress.get(fpath.name, [])
        queued_files.append({
            "name": fpath.name,
            "total": len(searches),
            "done": len([k for k in searches if k in done_keys]),
        })
    return render(request, "index.html", {
        "json_available": json_available,
        "current_counter": counter,
        "next_video": counter + 1,
        "total_videos_downloaded": total,
        "job": job,
        "job_running": job["running"] or job.get("queue_running", False),
        "drive_state": drive_load_state(),
        "pending_videos": [p.name for p in _pending_videos()],
        "queue_mode": queue_mode,
        "queued_files": queued_files,
        "progress": queue_overview(),
    })


def run_queued(request):
    """Bouton web unique : debloque l'envoi Drive si besoin, puis lance tout le JSON en file.

    Sert aussi de cible a l'auto-reveil de la page d'accueil, qui n'a pas de
    message a afficher : les erreurs sont donc renvoyees en messages Django.
    """
    if request.method != "POST":
        return redirect("home")

    # 1) Verrou : un traitement en cours (ou un processus tue apres un plantage).
    age = cron_lock_age()
    if age is not None and age <= 300:
        messages.error(request, "Un traitement est deja en cours, attendez sa fin.")
        return redirect("home")
    if age is not None:
        release_cron_lock()
        reset_job_state()
        messages.info(request, f"Verrou abandonne supprime ({int(age)}s). Relance du traitement.")

    # 2) Blocage Drive : on retente l'envoi des videos gardees en local, sinon
    #    le traitement ne pourrait que se rebloquer immediatement.
    if drive_load_state().get("blocked"):
        sent, kept, problem = flush_pending_videos(
            lambda m: messages.info(request, m))
        st = drive_load_state()
        if kept == 0:
            st["blocked"] = False
            st["reason"] = ""
            drive_save_state(st)
            messages.success(request, f"Debloque : {sent} video(s) envoyee(s) sur Drive.")
        else:
            if problem == "sature":
                st["reason"] = "Les 4 comptes Google Drive sont satures."
                summary = ("les 4 comptes Google Drive sont satures"
                           " — liberez de l'espace dans « Voir les videos ».")
            else:
                st["reason"] = f"Dernier probleme : {problem} (connexion/proxy ?)."
                summary = f"envoi impossible ({problem}) — verifiez la connexion / le proxy."
            st["blocked"] = True
            drive_save_state(st)
            messages.error(request, f"Toujours bloque : {summary}")
            return redirect("home")

    # 3) Reste-t-il quelque chose a traiter ?
    if not next_task_available():
        messages.error(request, "File d'attente vide : uploadez d'abord un JSON.")
        return redirect("home")

    # 4) Lancement.
    if not start_all_queued_async():
        messages.error(request, "Un traitement est deja en cours, attendez sa fin.")
    else:
        messages.success(request, "Traitement lance : toutes les recherches en attente vont s'enchainer.")
    return redirect("home")


def next_task_available():
    from .services import next_queued_task
    return next_queued_task() is not None


def retry_drive(request):
    """Reessaie l'envoi des videos gardees en local. Debloque si ca passe."""
    if request.method != "POST":
        return redirect("home")
    if is_running():
        messages.error(request, "Un traitement est en cours, reessayez apres sa fin.")
        return redirect("home")
    pending = _pending_videos()
    if not pending:
        st = drive_load_state()
        st["blocked"] = False
        st["reason"] = ""
        drive_save_state(st)
        messages.success(request, "Aucune video en attente. Chargement des JSON debloque.")
        return redirect("home")
    sent, kept, problem = flush_pending_videos(
        lambda m: messages.info(request, m))
    st = drive_load_state()
    if kept == 0:
        st["blocked"] = False
        st["reason"] = ""
        drive_save_state(st)
        messages.success(request, f"{sent} video(s) envoyee(s) sur Drive. Chargement des JSON debloque.")
    else:
        if problem == "sature":
            st["reason"] = "Les 4 comptes Google Drive sont satures."
            summary = "Drive sature."
        else:
            st["reason"] = f"Dernier probleme : {problem} (connexion/proxy ?)."
            summary = f"Envoi impossible ({problem}). Verifiez la connexion/proxy."
        st["blocked"] = True
        drive_save_state(st)
        messages.error(request, f"{sent} envoyee(s), {kept} gardee(s) : {summary}")
    return redirect("home")


def _video_sort_key(v):
    """Cle de tri : numero du nom (video_1 < video_2 < video_10), sinon date."""
    name = v.get("name", "") or ""
    nums = [int(n) for n in re.findall(r"\d+", name)]
    return (0 if nums else 1, nums, v.get("date", ""), name.lower())


def _drive_accounts():
    """Comptes connus (mapping) pour les onglets de la page videos."""
    from indexation.drive import load_mapping
    mapping = sorted(load_mapping(), key=lambda m: m["account"])
    return [{"account": m["account"], "email": m.get("email", "")} for m in mapping] or [
        {"account": 1, "email": ""}, {"account": 2, "email": ""},
        {"account": 3, "email": ""}, {"account": 4, "email": ""},
    ]


def videos_page(request, account=1):
    """Liste les videos d'un compte Drive : telechargement + suppression."""
    from indexation.drive import DriveAPI, load_mapping
    try:
        account = int(account)
    except (TypeError, ValueError):
        account = 1
    mapping = {m["account"]: m for m in load_mapping()}
    entry = mapping.get(account)
    videos = []
    error_message = None
    quota_txt = ""
    if entry is None:
        error_message = f"Compte {account} inconnu (mapping Drive absent)."
    else:
        try:
            api = DriveAPI(account)
            for f in api.list_files(entry["folder_id"]):
                size = int(f.get("size") or 0)
                meta = f.get("videoMediaMetadata") or {}
                w, h = meta.get("width"), meta.get("height")
                videos.append({
                    "id": f["id"],
                    "name": f.get("name", "?"),
                    "size_mo": round(size / 1024 / 1024, 1),
                    "date": (f.get("modifiedTime", "")[:10]),
                    "resolution": f"{w}x{h}" if w and h else "—",
                    "download_url": f"https://drive.usercontent.google.com/download?id={f['id']}&export=download&confirm=t",
                })
            # Du plus ancien au plus recent : video_1, video_2, ... video_100
            # (tri numerique sur le nom, puis date pour les noms sans numero).
            videos.sort(key=_video_sort_key)
            try:
                q = api.quota()
                if q["limited"]:
                    quota_txt = f"{q['usage'] // 1024 // 1024} / {q['limit'] // 1024 // 1024} Mo utilises"
                else:
                    quota_txt = "Quota illimite"
            except Exception:
                quota_txt = ""
        except Exception as e:
            error_message = f"Drive injoignable : {str(e)[:200]}"
    return render(request, "videos.html", {
        "accounts": _drive_accounts(),
        "current_account": account,
        "current_email": (entry or {}).get("email", ""),
        "videos": videos,
        "error_message": error_message,
        "quota_txt": quota_txt,
    })


def videos_delete(request, account):
    """Supprime (corbeille) une ou plusieurs videos d'un compte."""
    if request.method != "POST":
        return redirect("videos_account", account=account)
    from indexation.drive import DriveAPI
    ids = request.POST.getlist("file_ids")
    if not ids:
        messages.error(request, "Aucune video selectionnee.")
        return redirect("videos_account", account=account)
    ok, ko = 0, 0
    try:
        api = DriveAPI(int(account))
        for fid in ids:
            try:
                api.trash(fid)
                ok += 1
            except Exception:
                ko += 1
    except Exception as e:
        messages.error(request, f"Drive injoignable : {str(e)[:150]}")
        return redirect("videos_account", account=account)
    if ko:
        messages.error(request, f"{ok} supprimee(s), {ko} echec(s).")
    else:
        messages.success(request, f"{ok} video(s) mise(s) a la corbeille.")
    return redirect("videos_account", account=account)


def _log_download_error(account, file_id, message):
    """Journal local des erreurs de telechargement (job_queue est ignore par git)."""
    try:
        path = Path(settings.QUEUE_DIR) / "download_errors.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{stamp} | compte {account} | {file_id} | {message}\n")
    except Exception:
        pass


def videos_download_file(request, account, file_id):
    """Relais de telechargement d'une video Drive vers le navigateur.

    Le navigateur telecharge depuis notre domaine (meme origine) : le JS peut
    donc suivre la fin reelle de chaque video, la marquer et enchainer.
    """
    from indexation.drive import DriveAPI
    try:
        account = int(account)
        upstream = DriveAPI(account).open_download(file_id)
    except Exception as e:
        _log_download_error(account, file_id, f"ouverture impossible : {str(e)[:300]}")
        return HttpResponse(
            f"Telechargement impossible : {str(e)[:200]}",
            status=502, content_type="text/plain; charset=utf-8",
        )
    name = (request.GET.get("name") or f"video_{file_id}.mp4").strip()
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name)[:180] or f"video_{file_id}.mp4"
    if "." not in name:
        name += ".mp4"

    def stream():
        try:
            for chunk in upstream.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    yield chunk
        except Exception as e:
            _log_download_error(account, file_id, f"flux interrompu : {str(e)[:300]}")
            raise
        finally:
            upstream.close()

    response = StreamingHttpResponse(stream(), content_type="video/mp4")
    length = upstream.headers.get("Content-Length")
    if length:
        response["Content-Length"] = length
    ascii_name = name.encode("ascii", "ignore").decode().strip() or "video.mp4"
    response["Content-Disposition"] = (
        f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(name)}'
    )
    response["Cache-Control"] = "no-store"
    response["X-Accel-Buffering"] = "no"
    return response


def download_site_json(request):
    site_json_path = Path(settings.SITE_JSON_PATH)
    if not site_json_path.exists():
        raise Http404("json_du_site.json n'existe pas encore. Lancez d'abord un traitement.")
    return FileResponse(
        open(site_json_path, "rb"),
        as_attachment=True,
        filename="json_du_site.json",
        content_type="application/json",
    )


def job_status_api(request):
    state = load_site_json()
    if settings.PIPELINE_MODE == "queue":
        job = load_status_file()
    else:
        job = get_job_status()
    drive_state = drive_load_state()
    return JsonResponse({
        "running": job["running"] or job.get("queue_running", False),
        "current_search": job["current_search"],
        "counter": int(state.get("counter", 0)),
        "total": len(state.get("videos", [])),
        "json_available": Path(settings.SITE_JSON_PATH).exists(),
        "blocked": bool(drive_state.get("blocked")),
        "blocked_reason": drive_state.get("reason", ""),
        "progress": queue_overview(),
    })
