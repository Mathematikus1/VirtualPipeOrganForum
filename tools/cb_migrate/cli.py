"""Command-line interface for ``tools.cb_migrate``.

Subcommands:
- ``migrate``: migrate your own legacy Contrebombarde profile, owned sample sets,
  and recordings into Contrebombarde Next using the Import API.
- ``parse-local``: parse saved legacy HTML snapshots offline and print clean JSON
  to verify or tune selectors in ``tools/cb_migrate/parser.py``.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .client import (
    AuthError,
    ImportAPIError,
    LegacySiteClient,
    MigrationError,
    MigrationState,
    NewSiteImportClient,
    OwnershipError,
)
from .parser import ContrebombardeParser, _match_recording_id

DEFAULT_LEGACY_BASE_URL = "https://www.contrebombarde.com"


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _safe_filename(name: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._\-]+", "_", (name or "").strip()).strip("._")
    return cleaned or fallback


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.cb_migrate",
        description=(
            "Client-side migration tool for moving your own recordings, metadata, "
            "and owned sample sets from legacy contrebombarde.com to Contrebombarde Next "
            "(Python 3.10+ stdlib only)."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    # --- migrate ---
    p_mig = subparsers.add_parser(
        "migrate",
        help="Migrate your own profile, sample sets, and recordings via the Import API.",
    )
    p_mig.add_argument(
        "--server",
        required=True,
        help="Base URL of Contrebombarde Next (e.g. https://concert.example.org)",
    )
    p_mig.add_argument(
        "--token",
        default=os.environ.get("CB_IMPORT_TOKEN", ""),
        help="Personal Import Token from /import/ (or set CB_IMPORT_TOKEN env var).",
    )
    p_mig.add_argument(
        "--cookies",
        required=True,
        help="Path to Netscape cookies.txt exported while signed in to contrebombarde.com.",
    )
    p_mig.add_argument(
        "--profile-url",
        default=None,
        help="Your legacy profile URL (optional; auto-detected from logged-in banner).",
    )
    p_mig.add_argument(
        "--base-url",
        default=DEFAULT_LEGACY_BASE_URL,
        help=f"Legacy site base URL (default: {DEFAULT_LEGACY_BASE_URL}).",
    )
    p_mig.add_argument(
        "--delay",
        type=float,
        default=2.5,
        help="Polite delay in seconds between legacy site requests (default: 2.5).",
    )
    p_mig.add_argument(
        "--backup-dir",
        default=None,
        help="Optional directory to keep a local archival copy of downloaded audio/MIDI and metadata.",
    )
    p_mig.add_argument(
        "--state-file",
        default=".cb_migrate_state.json",
        help="JSON checkpoint file for resumable runs (default: .cb_migrate_state.json).",
    )
    p_mig.add_argument(
        "--skip-profile",
        action="store_true",
        help="Skip migrating profile bio, VPO setup, and owned sample sets.",
    )
    p_mig.add_argument(
        "--skip-recordings",
        action="store_true",
        help="Skip migrating audio/MIDI recordings.",
    )
    p_mig.add_argument(
        "--skip-playlists",
        action="store_true",
        help="Skip migrating legacy playlists.",
    )
    p_mig.add_argument(
        "--overwrite-profile",
        action="store_true",
        help="Overwrite non-empty profile fields on Contrebombarde Next (default: fill empty only).",
    )
    p_mig.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Migrate at most N new recordings (useful for testing the first 1-3 tracks).",
    )
    p_mig.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect and print what would be migrated without uploading or modifying server state.",
    )
    p_mig.add_argument(
        "--confirm-rights",
        action="store_true",
        help=(
            "Required unless --dry-run. Confirms that you hold the performance/recording "
            "rights to migrate these recordings to Contrebombarde Next."
        ),
    )

    # --- parse-local ---
    p_parse = subparsers.add_parser(
        "parse-local",
        help="Parse saved legacy HTML snapshots offline and print JSON to verify selectors.",
    )
    p_parse.add_argument(
        "--profile",
        default=None,
        help="Path to a saved legacy profile HTML file.",
    )
    p_parse.add_argument(
        "--uploads",
        default=None,
        help="Path to a saved legacy uploads listing HTML file.",
    )
    p_parse.add_argument(
        "--recording",
        default=None,
        help="Path to a saved legacy recording detail HTML file.",
    )
    p_parse.add_argument(
        "--playlists",
        default=None,
        help="Path to a saved legacy playlists listing HTML file.",
    )
    p_parse.add_argument(
        "--playlist-detail",
        default=None,
        help="Path to a saved legacy playlist detail/listen HTML file.",
    )
    p_parse.add_argument(
        "--external-id",
        default=None,
        help="Override external ID for --recording or --playlist-detail (otherwise inferred from HTML/filename).",
    )
    p_parse.add_argument(
        "--base-url",
        default=DEFAULT_LEGACY_BASE_URL,
        help=f"Base URL used to resolve relative links (default: {DEFAULT_LEGACY_BASE_URL}).",
    )

    return parser


def _infer_external_id_from_html(html: str, path: Path) -> str:
    rid = ContrebombardeParser.detect_recording_id(html)
    if rid:
        return rid
    m_digits = re.search(r"(\d+)", path.stem)
    if m_digits:
        return m_digits.group(1)
    return "sample"


def _infer_playlist_id_from_html(html: str, path: Path) -> str:
    pid = ContrebombardeParser.detect_playlist_id(html)
    if pid:
        return pid
    m_digits = re.search(r"(\d+)", path.stem)
    if m_digits:
        return m_digits.group(1)
    return ""


def _cmd_parse_local(args: argparse.Namespace) -> int:
    if not any(
        [args.profile, args.uploads, args.recording, args.playlists, args.playlist_detail]
    ):
        _log(
            "Error: provide at least one of --profile, --uploads, --recording, "
            "--playlists, or --playlist-detail."
        )
        return 2

    base_url = args.base_url.rstrip("/")
    output: dict[str, Any] = {"base_url": base_url}

    if args.profile:
        p_path = Path(args.profile)
        if not p_path.is_file():
            _log(f"Error: profile HTML not found: {p_path}")
            return 2
        html = p_path.read_text(encoding="utf-8", errors="replace")
        output["logged_in_user"] = ContrebombardeParser.parse_logged_in_user(html, base_url)
        output["profile"] = ContrebombardeParser.parse_profile_and_sample_sets(html, base_url)

    if args.uploads:
        u_path = Path(args.uploads)
        if not u_path.is_file():
            _log(f"Error: uploads HTML not found: {u_path}")
            return 2
        html = u_path.read_text(encoding="utf-8", errors="replace")
        if "logged_in_user" not in output:
            output["logged_in_user"] = ContrebombardeParser.parse_logged_in_user(html, base_url)
        output["uploads"] = ContrebombardeParser.parse_uploads_list(html, base_url)

    if args.recording:
        r_path = Path(args.recording)
        if not r_path.is_file():
            _log(f"Error: recording HTML not found: {r_path}")
            return 2
        html = r_path.read_text(encoding="utf-8", errors="replace")
        if "logged_in_user" not in output:
            output["logged_in_user"] = ContrebombardeParser.parse_logged_in_user(html, base_url)
        ext_id = args.external_id or _infer_external_id_from_html(html, r_path)
        output["recording"] = ContrebombardeParser.parse_recording_detail(html, base_url, ext_id)

    if args.playlists:
        pl_path = Path(args.playlists)
        if not pl_path.is_file():
            _log(f"Error: playlists HTML not found: {pl_path}")
            return 2
        html = pl_path.read_text(encoding="utf-8", errors="replace")
        if "logged_in_user" not in output:
            output["logged_in_user"] = ContrebombardeParser.parse_logged_in_user(html, base_url)
        output["playlists"] = ContrebombardeParser.parse_playlists_list(html, base_url)

    if args.playlist_detail:
        pd_path = Path(args.playlist_detail)
        if not pd_path.is_file():
            _log(f"Error: playlist detail HTML not found: {pd_path}")
            return 2
        html = pd_path.read_text(encoding="utf-8", errors="replace")
        if "logged_in_user" not in output:
            output["logged_in_user"] = ContrebombardeParser.parse_logged_in_user(html, base_url)
        ext_id = args.external_id or _infer_playlist_id_from_html(html, pd_path) or None
        output["playlist_detail"] = ContrebombardeParser.parse_playlist_detail(
            html, base_url, ext_id
        )

    print(json.dumps(output, indent=2, ensure_ascii=False))
    return 0


def _collect_all_uploads(
    legacy: LegacySiteClient, uploads_url: str
) -> list[dict[str, Any]]:
    """Paginate through all legacy upload listing pages (following 'View All' when available)."""
    all_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    visited_pages: set[str] = set()
    next_url: str | None = uploads_url
    page_num = 0

    while next_url and next_url not in visited_pages:
        visited_pages.add(next_url)
        page_num += 1
        _log(f"Scanning uploads page {page_num}: {next_url}")
        html, final_url = legacy.fetch_html(next_url)
        visited_pages.add(final_url)
        parsed = ContrebombardeParser.parse_uploads_list(html, final_url)
        view_all_url = parsed.get("view_all_url")
        if view_all_url and view_all_url not in visited_pages:
            _log(f"Following 'View All' uploads link: {view_all_url}")
            visited_pages.add(view_all_url)
            html, final_url = legacy.fetch_html(view_all_url)
            visited_pages.add(final_url)
            parsed = ContrebombardeParser.parse_uploads_list(html, final_url)
        for item in parsed["items"]:
            rid = item["external_source_id"]
            if rid not in seen_ids:
                seen_ids.add(rid)
                all_items.append(item)
        next_url = parsed.get("next_page_url")

    return all_items


def _migrate_single_recording(
    *,
    legacy: LegacySiteClient,
    target: NewSiteImportClient,
    logged_in_user: dict[str, Any],
    item: dict[str, str],
    max_upload_bytes: int | None,
    backup_dir: Path | None,
    dry_run: bool,
) -> str:
    """Migrate a single recording. Returns ``'migrated'``, ``'skipped'``, or ``'dry_run'``."""
    ext_id = item["external_source_id"]
    rec_url = item["url"]
    html, final_url = legacy.fetch_html(rec_url)
    rec = ContrebombardeParser.parse_recording_detail(html, final_url, ext_id)

    # Strict ownership guard on every track
    legacy.verify_recording_ownership(rec, logged_in_user)

    if not rec.get("title"):
        rec["title"] = item.get("title") or f"Recording {ext_id}"
    if not rec.get("original_published_at") and item.get("date_text"):
        rec["original_published_at"] = ContrebombardeParser.normalize_legacy_date(item["date_text"])

    if not rec.get("audio_url"):
        raise MigrationError(f"No downloadable audio URL found on {final_url}")

    if dry_run:
        summary = {
            "external_source_id": ext_id,
            "title": rec["title"],
            "composer_name": rec["composer_name"],
            "catalogue_number": rec["catalogue_number"],
            "period_genre_name": rec.get("period_genre_name", ""),
            "sample_sets": rec["sample_sets"],
            "vpo_software_name": rec["vpo_software_name"],
            "vpo_software_version": rec.get("vpo_software_version", ""),
            "acoustics": rec["acoustics"],
            "is_live_performance": rec["is_live_performance"],
            "original_published_at": rec["original_published_at"],
            "audio_url": rec["audio_url"],
            "midi_url": rec["midi_url"],
            "cover_url": rec.get("cover_url", ""),
        }
        print(json.dumps({"dry_run_recording": summary}, indent=2, ensure_ascii=False))
        return "dry_run"

    temp_ctx = None
    if backup_dir is not None:
        work_dir = backup_dir / ext_id
        work_dir.mkdir(parents=True, exist_ok=True)
    else:
        temp_ctx = tempfile.TemporaryDirectory(prefix=f"cb_migrate_{ext_id}_")
        work_dir = Path(temp_ctx.name)

    try:
        audio_name = _safe_filename(rec.get("audio_filename") or "", f"recording_{ext_id}.mp3")
        audio_path, audio_size, audio_ct = legacy.download_file(
            rec["audio_url"], work_dir / audio_name
        )
        if max_upload_bytes is not None and audio_size > max_upload_bytes:
            mb = audio_size / (1024 * 1024)
            limit_mb = max_upload_bytes / (1024 * 1024)
            raise MigrationError(
                f"Audio file '{audio_path.name}' is {mb:.1f} MB, exceeding server limit of {limit_mb:.0f} MB."
            )

        midi_path: Path | None = None
        midi_size = 0
        midi_ct = "audio/midi"
        if rec.get("midi_url"):
            midi_name = _safe_filename(rec.get("midi_filename") or "", f"recording_{ext_id}.mid")
            midi_path, midi_size, midi_ct = legacy.download_file(
                rec["midi_url"], work_dir / midi_name
            )

        if backup_dir is not None:
            meta_file = work_dir / "metadata.json"
            meta_file.write_text(
                json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )

        init_payload: dict[str, Any] = {
            "external_source": "contrebombarde_legacy",
            "external_source_id": ext_id,
            "title": rec["title"],
            "rights_confirmed": True,
            "composer_name": rec["composer_name"],
            "catalogue_number": rec["catalogue_number"],
            "period_genre_name": rec.get("period_genre_name", ""),
            "sample_sets": rec["sample_sets"],
            "create_missing_sample_sets": True,
            "vpo_software_name": rec["vpo_software_name"],
            "vpo_software_version": rec.get("vpo_software_version", ""),
            "acoustics": rec["acoustics"],
            "is_live_performance": rec["is_live_performance"],
            "registration_notes": rec["registration_notes"],
            "description": rec["description"],
            "tags": rec["tags"],
            "score_url": rec["score_url"],
            "youtube_url": rec["youtube_url"],
            "allow_download": True,
            "original_published_at": rec["original_published_at"],
            "suppress_auto_forum_topic": True,
            "audio_filename": audio_path.name,
            "audio_size_bytes": audio_size,
            "audio_content_type": audio_ct,
            "midi_filename": midi_path.name if midi_path else "",
            "midi_size_bytes": midi_size if midi_path else 0,
        }

        init_resp = target.init_recording(init_payload)
        if init_resp.get("already_exists"):
            _log(f"  -> Server reports recording #{ext_id} already exists; skipping upload.")
            return "skipped"

        recording_id = str(init_resp["recording_id"])
        audio_upload = init_resp["audio_upload"]
        audio_key = target.upload_file(audio_upload, audio_path, content_type=audio_ct)

        midi_key: str | None = None
        if midi_path is not None and init_resp.get("midi_upload"):
            midi_key = target.upload_file(
                init_resp["midi_upload"], midi_path, content_type=midi_ct
            )

        target.complete_recording(recording_id, audio_key, midi_key)
        return "migrated"
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def _cmd_migrate(args: argparse.Namespace) -> int:
    if not args.dry_run and not args.confirm_rights:
        _log(
            "Error: --confirm-rights is required to run a live migration (unless --dry-run is set).\n"
            "Pass --confirm-rights to confirm you own the performance/recording rights for all "
            "tracks in your legacy account."
        )
        return 2

    if not args.token:
        _log(
            "Error: --token is required (or set the CB_IMPORT_TOKEN environment variable).\n"
            "Generate a Personal Import Token at {server}/import/."
        )
        return 2

    if args.delay < 0.5:
        _log(
            f"Warning: --delay {args.delay}s is very low; please be respectful to legacy "
            "contrebombarde.com (recommended >= 2.5s)."
        )

    backup_dir = Path(args.backup_dir).expanduser() if args.backup_dir else None
    state = MigrationState(args.state_file)

    try:
        target = NewSiteImportClient(args.server, args.token)
        status = target.get_status()
        target_user = status.get("user")
        max_upload_mb = status.get("max_upload_mb")
        max_upload_bytes = int(max_upload_mb * 1024 * 1024) if max_upload_mb else None
        server_existing_ids = {str(x) for x in (status.get("existing_ids") or [])}
        _log(
            f"Connected to Contrebombarde Next ({args.server}) as {target_user!r} "
            f"(max_upload_mb={max_upload_mb}, already_imported={len(server_existing_ids)})."
        )

        legacy = LegacySiteClient(
            args.cookies,
            base_url=args.base_url,
            delay_sec=args.delay,
        )
        logged_in_user = legacy.verify_logged_in(args.profile_url or f"{args.base_url.rstrip('/')}/")
        _log(
            f"Authenticated on legacy site as {logged_in_user.get('username')!r} "
            f"(user_id={logged_in_user.get('user_id')!r})."
        )

        profile_url = args.profile_url or logged_in_user.get("profile_url")
        if not profile_url:
            raise MigrationError(
                "Could not auto-detect your legacy profile URL from the logged-in header. "
                "Pass --profile-url explicitly."
            )
        legacy.verify_profile_ownership(profile_url, logged_in_user)

        _log(f"Fetching legacy profile: {profile_url}")
        profile_html, profile_final_url = legacy.fetch_html(profile_url)
        profile_data = ContrebombardeParser.parse_profile_and_sample_sets(
            profile_html, profile_final_url
        )

        # --- Step 1: Profile & Owned Sample Sets ---
        if not args.skip_profile:
            if state.profile_migrated and not args.overwrite_profile and not args.dry_run:
                _log("Profile already migrated in state file; skipping (pass --overwrite-profile to re-send).")
            else:
                profile_payload = {
                    "bio": profile_data["bio"],
                    "location": profile_data["location"],
                    "vpo_setup": profile_data["vpo_setup"],
                    "website_url": profile_data["website_url"],
                    "youtube_url": profile_data["youtube_url"],
                    "overwrite": bool(args.overwrite_profile),
                    "create_missing_sample_sets": True,
                    "owned_sample_sets": profile_data["owned_sample_sets"],
                }
                if args.dry_run:
                    print(json.dumps({"dry_run_profile": profile_payload}, indent=2, ensure_ascii=False))
                else:
                    target.import_profile(profile_payload)
                    state.mark_profile_migrated()
                    _log(
                        f"Profile migrated ({len(profile_data['owned_sample_sets'])} owned sample sets)."
                    )

        # --- Step 2: Recordings ---
        migrated_count = 0
        skipped_count = 0
        failed_count = 0

        if not args.skip_recordings:
            uploads_url = profile_data.get("uploads_url")
            if not uploads_url:
                raise MigrationError(
                    f"Could not find uploads link on profile page {profile_final_url}. "
                    "Save the profile HTML and inspect it with 'parse-local --profile ...'."
                )

            items = _collect_all_uploads(legacy, uploads_url)
            _log(f"Found {len(items)} legacy recording(s) across upload pages.")

            processed_new = 0
            for idx, item in enumerate(items, start=1):
                ext_id = item["external_source_id"]
                if ext_id in server_existing_ids or state.is_imported(ext_id):
                    _log(f"[{idx}/{len(items)}] Skipping #{ext_id} ({item['title']}) — already migrated.")
                    skipped_count += 1
                    continue

                if args.limit is not None and processed_new >= args.limit:
                    _log(f"Reached --limit={args.limit}; stopping.")
                    break

                processed_new += 1
                _log(f"[{idx}/{len(items)}] Processing #{ext_id}: {item['title']}")
                try:
                    outcome = _migrate_single_recording(
                        legacy=legacy,
                        target=target,
                        logged_in_user=logged_in_user,
                        item=item,
                        max_upload_bytes=max_upload_bytes,
                        backup_dir=backup_dir,
                        dry_run=args.dry_run,
                    )
                    if outcome == "migrated":
                        state.mark_imported(ext_id)
                        migrated_count += 1
                        _log(f"  -> Imported #{ext_id} successfully.")
                    elif outcome == "skipped":
                        state.mark_imported(ext_id)
                        skipped_count += 1
                    else:
                        migrated_count += 1
                except OwnershipError:
                    raise
                except (MigrationError, ImportAPIError) as exc:
                    failed_count += 1
                    _log(f"  -> FAILED #{ext_id}: {exc}")
                    if not args.dry_run:
                        state.mark_failed(ext_id, str(exc))

        # --- Step 3: Playlists ---
        playlists_migrated = 0
        playlists_failed = 0
        if not args.skip_playlists:
            playlists_url = profile_data.get("playlists_url")
            if playlists_url:
                _log(f"Fetching legacy playlists: {playlists_url}")
                pl_list_html, pl_list_final_url = legacy.fetch_html(playlists_url)
                pl_parsed = ContrebombardeParser.parse_playlists_list(
                    pl_list_html, pl_list_final_url
                )
                playlists = pl_parsed.get("playlists") or []
                _log(f"Found {len(playlists)} legacy playlist(s).")
                for idx, pl_item in enumerate(playlists, start=1):
                    pl_ext_id = pl_item["external_source_id"]
                    pl_url = pl_item["url"]
                    _log(
                        f"[Playlist {idx}/{len(playlists)}] Processing #{pl_ext_id}: "
                        f"{pl_item['title']}"
                    )
                    try:
                        pl_html, pl_final_url = legacy.fetch_html(pl_url)
                        pl_detail = ContrebombardeParser.parse_playlist_detail(
                            pl_html, pl_final_url, pl_ext_id
                        )
                        pl_title = pl_detail.get("title") or pl_item["title"]
                        track_ids = [
                            t["external_source_id"]
                            for t in (pl_detail.get("tracks") or [])
                            if t.get("external_source_id")
                        ]
                        pl_payload = {
                            "external_source": "contrebombarde_legacy",
                            "external_source_id": pl_ext_id,
                            "title": pl_title,
                            "is_public": True,
                            "recording_external_ids": track_ids,
                        }
                        if args.dry_run:
                            print(
                                json.dumps(
                                    {"dry_run_playlist": pl_payload},
                                    indent=2,
                                    ensure_ascii=False,
                                )
                            )
                            playlists_migrated += 1
                        else:
                            pl_resp = target.import_playlist(pl_payload)
                            playlists_migrated += 1
                            linked_n = len(pl_resp.get("linked_external_ids") or [])
                            missing_n = len(pl_resp.get("missing_external_ids") or [])
                            _log(
                                f"  -> Imported playlist #{pl_ext_id} ({pl_title!r}): "
                                f"{linked_n} linked, {missing_n} missing."
                            )
                    except (MigrationError, ImportAPIError) as exc:
                        playlists_failed += 1
                        _log(f"  -> FAILED playlist #{pl_ext_id}: {exc}")

        mode_label = "DRY RUN COMPLETE" if args.dry_run else "MIGRATION SUMMARY"
        _log(
            f"\n=== {mode_label} ===\n"
            f"  Recordings migrated: {migrated_count}\n"
            f"  Recordings skipped:  {skipped_count}\n"
            f"  Recordings failed:   {failed_count}\n"
            f"  Playlists migrated:  {playlists_migrated}\n"
            f"  Playlists failed:    {playlists_failed}\n"
            f"  State:               {state.path}"
        )
        return 1 if (failed_count > 0 or playlists_failed > 0) else 0

    except (AuthError, OwnershipError, ImportAPIError, MigrationError) as exc:
        _log(f"Error: {exc}")
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "parse-local":
        return _cmd_parse_local(args)
    if args.command == "migrate":
        return _cmd_migrate(args)
    parser.error(f"Unknown command: {args.command}")
    return 2
