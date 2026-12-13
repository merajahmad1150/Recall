"""library_routes.py -- the Library page: authors, Roman copies, old-text recovery, catalog status."""
import logging
import threading
from flask import request, jsonify, render_template

from core import catalog
from core import roman_store
from core import recovery
from core import learning

log = logging.getLogger("recall")


def register(app, login_required, admin_required) -> None:
    @app.route("/library")
    @login_required
    def library_page():
        return render_template("library.html")

    @app.route("/api/library/docs")
    @login_required
    def api_library_docs():
        col = request.args.get("collection", "")
        docs = catalog.list_docs(col)
        cols = sorted({d["collection"] for d in catalog.list_docs("")})
        return jsonify({"docs": docs, "collections": cols, "status": catalog.status()})

    @app.route("/api/library/author", methods=["POST"])
    @login_required
    def api_library_author():
        d = request.get_json() or {}
        items = d.get("items")
        if items is None:
            items = [{"collection": d.get("collection", ""), "filename": d.get("filename", "")}]
        n = 0
        for it in items:
            if it.get("collection") and it.get("filename"):
                catalog.set_author(it["collection"], it["filename"], d.get("author", ""))
                n += 1
        return jsonify({"success": True, "updated": n})

    @app.route("/api/library/status")
    @login_required
    def api_library_status():
        try:
            from core import semantic_search
            sem = {"available": semantic_search.is_available()}
        except Exception:
            sem = {"available": False}
        return jsonify({"catalog": catalog.status(), "roman": roman_store.status(), "meaning": sem,
                        "recovery": recovery.last_report()})

    @app.route("/api/library/recover", methods=["POST"])
    @login_required
    @admin_required
    def api_library_recover():
        dry = bool((request.get_json() or {}).get("dry_run", True))
        try:
            return jsonify({"success": True, **recovery.run(dry_run=dry)})
        except Exception as e:
            log.error(f"RECOVERY failed: {e}", exc_info=True)
            return jsonify({"success": False, "error": f"{type(e).__name__}: {e}"}), 500

    @app.route("/api/library/resync", methods=["POST"])
    @login_required
    @admin_required
    def api_library_resync():
        force = bool((request.get_json() or {}).get("force"))
        threading.Thread(target=lambda: catalog.sync(force=force), name="catalog-manual", daemon=True).start()
        return jsonify({"success": True})

    @app.route("/api/library/roman_kick", methods=["POST"])
    @login_required
    @admin_required
    def api_library_roman_kick():
        roman_store.start_run()
        log.info("ROMAN run started by the user (Library page)")
        return jsonify({"success": True})

    @app.route("/api/library/roman_stop", methods=["POST"])
    @login_required
    @admin_required
    def api_library_roman_stop():
        roman_store.stop_run()
        log.info("ROMAN run stopped by the user (Library page)")
        return jsonify({"success": True})

    @app.route("/api/library/roman_settings", methods=["POST"])
    @login_required
    @admin_required
    def api_library_roman_settings():
        d = request.get_json() or {}
        s = roman_store.set_settings(auto=d.get("auto"), daily_budget=d.get("daily_budget"))
        if s["auto"]:
            roman_store.start_worker()
            roman_store.kick()
        return jsonify({"success": True, "settings": s})

    @app.route("/api/learning/stats")
    @login_required
    def api_learning_stats():
        return jsonify(learning.stats())

    @app.route("/api/learning/toggle", methods=["POST"])
    @login_required
    @admin_required
    def api_learning_toggle():
        learning.set_enabled(bool((request.get_json() or {}).get("on", True)))
        return jsonify({"success": True})

    @app.route("/api/learning/teach", methods=["POST"])
    @login_required
    def api_learning_teach():
        d = request.get_json() or {}
        ok = learning.add_alias(d.get("term", ""), d.get("alias", ""), source="taught", weight=2.0)
        return jsonify({"success": ok})

    @app.route("/api/learning/remove", methods=["POST"])
    @login_required
    @admin_required
    def api_learning_remove():
        d = request.get_json() or {}
        learning.remove_alias(d.get("term", ""), d.get("alias", ""))
        return jsonify({"success": True})

    @app.route("/api/learning/reflect", methods=["POST"])
    @login_required
    @admin_required
    def api_learning_reflect():
        return jsonify({"success": True, **learning.reflect()})

    @app.route("/api/library/view")
    @login_required
    def api_library_view():
        col, fn = request.args.get("collection", ""), request.args.get("filename", "")
        which = request.args.get("which", "original")
        rec = catalog.doc_record(col, fn)
        if not rec:
            return jsonify({"error": "not found"}), 404
        if which == "roman":
            text = roman_store.roman_text(col, fn) or ""
        else:
            text = roman_store.original_text(col, fn)
            if text is None:
                text = "\n".join(catalog.doc_lines(rec["id"]))
        return jsonify({"title": rec["title"], "text": text[:60000], "truncated": len(text) > 60000})
