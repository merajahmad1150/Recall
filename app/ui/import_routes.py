"""import_routes.py -- the Import page: Website, Google Drive, folder on this computer, Smart paste."""
import logging
import threading
from flask import request, jsonify, render_template

from ingest import import_jobs
from core import smart_paste
from ingest import web_import
from ingest import drive_import

log = logging.getLogger("recall")


def register(app, login_required, admin_required) -> None:
    @app.route("/import")
    @login_required
    def import_page():
        return render_template("import.html", categories=smart_paste.CATEGORIES)

    @app.route("/api/import/start", methods=["POST"])
    @login_required
    @admin_required
    def api_import_start():
        d = request.get_json() or {}
        kind = d.get("kind")
        try:
            if kind == "web":
                url = (d.get("url") or "").strip()
                if not url:
                    return jsonify({"error": "Paste a website address."}), 400
                params = {"url": url, "collection": (d.get("collection") or "").strip(),
                          "max_pages": int(d.get("max_pages") or 300), "max_depth": int(d.get("max_depth") or 6),
                          "images": bool(d.get("images", True)), "documents": bool(d.get("documents", True)),
                          "videos": bool(d.get("videos", True)), "transcribe_videos": bool(d.get("transcribe_videos", False)),
                          "respect_robots": bool(d.get("respect_robots", True)),
                          "include_subdomains": bool(d.get("include_subdomains", False)),
                          "allow_private": bool(d.get("allow_private", False))}
                params["max_pages"] = max(1, min(params["max_pages"], 5000))
                job = import_jobs.start("web", f"Website {url}", params, web_import.run)
            elif kind == "drive":
                url = (d.get("url") or "").strip()
                if not drive_import.is_drive_link(url):
                    return jsonify({"error": "Paste a Google Drive file or folder link."}), 400
                job = import_jobs.start("drive", f"Google Drive {url[:60]}",
                                        {"url": url, "collection": (d.get("collection") or "").strip() or "Google Drive",
                                         "transcribe": bool(d.get("transcribe", False)), "language": d.get("language")},
                                        drive_import.run_drive)
            elif kind == "local":
                path = (d.get("path") or "").strip()
                if not path:
                    return jsonify({"error": "Type the folder path."}), 400
                job = import_jobs.start("local", f"Folder {path[:60]}",
                                        {"path": path, "collection": (d.get("collection") or "").strip(),
                                         "transcribe": bool(d.get("transcribe", False)), "language": d.get("language")},
                                        drive_import.run_local)
            else:
                return jsonify({"error": "Unknown import type."}), 400
        except Exception as e:
            log.error(f"IMPORT could not start: {e}", exc_info=True)
            return jsonify({"error": f"{type(e).__name__}: {e}"}), 500
        return jsonify({"success": True, "id": job.id})

    @app.route("/api/import/status/<job_id>")
    @login_required
    def api_import_status(job_id):
        j = import_jobs.get(job_id)
        if not j:
            return jsonify({"error": "unknown job"}), 404
        return jsonify(j.to_dict())

    @app.route("/api/import/jobs")
    @login_required
    def api_import_jobs():
        return jsonify({"jobs": import_jobs.list_jobs()})

    @app.route("/api/import/cancel/<job_id>", methods=["POST"])
    @login_required
    @admin_required
    def api_import_cancel(job_id):
        return jsonify({"success": import_jobs.cancel(job_id)})

    # ── Smart paste ──
    @app.route("/api/smartpaste/analyze", methods=["POST"])
    @login_required
    def api_smartpaste_analyze():
        d = request.get_json() or {}
        text = d.get("text") or ""
        if len(text.strip()) < 20:
            return jsonify({"error": "Paste some text first."}), 400
        try:
            res = smart_paste.analyze(text, use_ai=bool(d.get("use_ai", True)),
                                      merge_stanzas=bool(d.get("merge_stanzas", True)))
            for it in res["items"]:
                it["collection"] = smart_paste.collection_for(it["category"], it["author"])
            return jsonify({"success": True, **res})
        except Exception as e:
            log.error(f"SMARTPASTE analyze failed: {e}", exc_info=True)
            return jsonify({"error": f"{type(e).__name__}: {e}"}), 500

    @app.route("/api/smartpaste/estimate", methods=["POST"])
    @login_required
    def api_smartpaste_estimate():
        text = (request.get_json() or {}).get("text") or ""
        return jsonify({"requests": smart_paste.estimate_requests(text)})

    @app.route("/api/smartpaste/commit", methods=["POST"])
    @login_required
    def api_smartpaste_commit():
        d = request.get_json() or {}
        items = [i for i in (d.get("items") or []) if i.get("text", "").strip()]
        if not items:
            return jsonify({"error": "Nothing selected."}), 400
        try:
            return jsonify({"success": True, **smart_paste.commit(items, d.get("original") or "")})
        except Exception as e:
            log.error(f"SMARTPASTE commit failed: {e}", exc_info=True)
            return jsonify({"error": f"{type(e).__name__}: {e}"}), 500
