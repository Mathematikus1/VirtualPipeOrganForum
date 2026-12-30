"""Idempotent local demo data seeder for Virtual Pipe Organ.

Usage:
    python manage.py seed_demo

Safe to run repeatedly: uses get_or_create / existence checks everywhere so no
duplicate users, catalog entries, recordings, forum posts, reactions, or DMs
are created on subsequent runs.
"""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import (
    Composer,
    LiturgicalSeason,
    PeriodGenre,
    SampleSet,
    VPOSoftware,
)
from apps.core.models import SiteConfig
from apps.forum.models import ForumCategory, ForumPost, ForumTopic
from apps.forum.services import (
    create_forum_post,
    ensure_default_categories,
    ensure_recording_topic,
)
from apps.interactions.models import DirectMessage, Reaction
from apps.interactions.services import (
    ensure_default_reaction_types,
    send_direct_message,
    toggle_reaction,
)
from apps.media_pipeline.ffmpeg_processor import sha256_file
from apps.media_pipeline.models import MediaAsset, TranscodeJob
from apps.media_pipeline.storage import get_hot_storage
from apps.media_pipeline.worker import run_once
from apps.recordings.models import (
    Playlist,
    PlaylistItem,
    Recital,
    RecitalItem,
    Recording,
)
from apps.sponsorships.models import SupporterTier


def _synthesize_organ_wav(
    dest_path: Path,
    *,
    left_expr: str,
    right_expr: str,
    duration_sec: float = 5.0,
) -> Path:
    """Synthesize a warm 48 kHz 16-bit stereo pipe-organ chord WAV via local FFmpeg."""
    ffmpeg_bin = getattr(settings, "FFMPEG_BIN", "ffmpeg")
    aeval_spec = f"aevalsrc='{left_expr}|{right_expr}':s=48000:d={duration_sec:.1f}"
    fade_out_start = max(0.5, duration_sec - 0.8)
    af_filter = f"afade=t=in:st=0:d=0.6,afade=t=out:st={fade_out_start:.1f}:d=0.8"

    cmd = [
        ffmpeg_bin,
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        aeval_spec,
        "-af",
        af_filter,
        "-c:a",
        "pcm_s16le",
        "-ar",
        "48000",
        "-ac",
        "2",
        str(dest_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not dest_path.is_file():
        raise CommandError(
            f"FFmpeg failed synthesizing demo organ WAV ({dest_path.name}): "
            f"{proc.stderr.strip() or f'exit {proc.returncode}'}"
        )
    return dest_path


def _ensure_reaction(user: User, target_type: str, target_obj, reaction_code: str) -> bool:
    """Idempotently add a curated reaction without toggling an existing one off."""
    target_id = str(target_obj.pk)
    already_exists = Reaction.objects.filter(
        user=user,
        reaction_type__code=reaction_code,
        target_type=target_type,
        target_id=target_id,
    ).exists()
    if already_exists:
        return False
    res = toggle_reaction(user, target_type, target_id, reaction_code)
    return bool(res.get("ok") and res.get("active"))


def _ensure_forum_reply(
    topic: ForumTopic,
    author: User,
    body_markdown: str,
    *,
    parent: ForumPost | None = None,
) -> tuple[ForumPost, bool]:
    """Idempotently create a forum post or nested reply via create_forum_post()."""
    expected_depth = (parent.depth + 1) if parent is not None else 0
    existing = ForumPost.objects.filter(
        topic=topic,
        author=author,
        parent=parent,
        depth=expected_depth,
        body_markdown=body_markdown.strip(),
        deleted_at__isnull=True,
    ).first()
    if existing is not None:
        return existing, False

    post, notice = create_forum_post(
        topic=topic,
        author=author,
        body_markdown=body_markdown,
        parent=parent,
    )
    if post is None:
        raise CommandError(f"Failed creating demo forum post in '{topic.title}': {notice}")
    return post, True


class Command(BaseCommand):
    help = "Seed an idempotent local Virtual Pipe Organ demo dataset with real transcoded audio & verified FLAC archives."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--allow-non-debug",
            action="store_true",
            default=False,
            help="Explicitly allow seeding demo accounts/data when DEBUG=False (NOT recommended for production).",
        )

    def handle(self, *args, **options) -> None:
        del args
        if not getattr(settings, "DEBUG", False) and not options.get("allow_non_debug"):
            raise CommandError(
                "Refusing to run seed_demo when DEBUG=False because it creates demo accounts "
                "with well-known passwords. Re-run with --allow-non-debug only if you explicitly "
                "intend to populate a non-DEBUG environment."
            )

        # 1. Core singleton, reaction types, supporter tiers, and default forum categories
        site_config = SiteConfig.get_solo()
        reaction_types = ensure_default_reaction_types()
        categories = ensure_default_categories()
        supporter_tiers = self._seed_supporter_tiers()

        # 2. Demo Users
        users = self._seed_users()
        admin_user = users["admin"]
        hans = users["curator_hans"]
        claire = users["organist_claire"]

        # 3. Canonical Catalog Lookups
        composers = self._seed_composers(curator=hans)
        periods = self._seed_period_genres()
        seasons = self._seed_liturgical_seasons()
        vpo_software = self._seed_vpo_software()

        # 4. Rich Organ Sample Sets + Claire's owned sample sets
        sample_sets = self._seed_sample_sets(
            curator=hans,
            claire=claire,
            vpo_software=vpo_software,
        )

        # 5. Demo Recordings + Real FFmpeg Transcode + Verified Cold FLAC Archive
        recordings = self._seed_recordings(
            hans=hans,
            claire=claire,
            composers=composers,
            periods=periods,
            seasons=seasons,
            vpo_software=vpo_software,
            sample_sets=sample_sets,
        )
        rec_bach = recordings["bach"]
        rec_durufle = recordings["durufle"]

        # 6. Linked recording forum thread nested replies (depth 0, 1, 2) + General forum topic
        bach_topic = ensure_recording_topic(rec_bach)
        ensure_recording_topic(rec_durufle)
        nested_created = self._seed_recording_replies(
            topic=bach_topic,
            hans=hans,
            claire=claire,
        )
        general_topic = self._seed_general_forum_topic(
            categories=categories,
            hans=hans,
            claire=claire,
        )

        # 7. Curated Reactions (+1, Applause, Heart)
        reactions_added = self._seed_reactions(
            admin_user=admin_user,
            hans=hans,
            claire=claire,
            rec_bach=rec_bach,
            rec_durufle=rec_durufle,
            sample_sets=sample_sets,
            bach_topic=bach_topic,
        )

        # 8. Sample Recital, Playlist, and Direct Message
        recital = self._seed_recital(
            curator=hans,
            rec_bach=rec_bach,
            rec_durufle=rec_durufle,
        )
        playlist = self._seed_playlist(
            owner=claire,
            rec_bach=rec_bach,
            rec_durufle=rec_durufle,
        )
        dm_created = self._seed_direct_message(sender=hans, recipient=claire)

        # 9. Crisp Summary Output
        self._print_summary(
            site_config=site_config,
            reaction_types=reaction_types,
            categories=categories,
            composers=composers,
            periods=periods,
            seasons=seasons,
            vpo_software=vpo_software,
            sample_sets=sample_sets,
            recordings=[rec_bach, rec_durufle],
            general_topic=general_topic,
            nested_created=nested_created,
            reactions_added=reactions_added,
            recital=recital,
            playlist=playlist,
            dm_created=dm_created,
            supporter_tiers=supporter_tiers,
        )

    def _seed_supporter_tiers(self) -> list[SupporterTier]:
        """Idempotently seed sample non-profit supporter tiers."""
        tier_specs = [
            {
                "name": "Principal 8'",
                "slug": "principal-8",
                "badge_label": "Principal 8' Supporter",
                "badge_icon": "★",
                "badge_color": SupporterTier.BADGE_EMERALD,
                "min_monthly_cents": 500,
                "currency": "EUR",
                "bonus_storage_gb": 10,
                "sort_order": 10,
                "description": (
                    "Helps cover monthly audio streaming bandwidth and community hosting costs."
                ),
                "perks_markdown": (
                    "- **+10 GiB** bonus recording storage quota\n"
                    "- **Principal 8'** supporter badge on your profile, recordings, and forum posts"
                ),
            },
            {
                "name": "Bombarde 16'",
                "slug": "bombarde-16",
                "badge_label": "Bombarde 16' Supporter",
                "badge_icon": "✦",
                "badge_color": SupporterTier.BADGE_BURGUNDY,
                "min_monthly_cents": 1000,
                "currency": "EUR",
                "bonus_storage_gb": 25,
                "sort_order": 20,
                "description": (
                    "Supports lossless FLAC cold-archive storage and off-site database backups."
                ),
                "perks_markdown": (
                    "- **+25 GiB** bonus recording storage quota\n"
                    "- **Bombarde 16'** supporter badge on your profile, recordings, and forum posts"
                ),
            },
            {
                "name": "Contrebombarde 32'",
                "slug": "contrebombarde-32",
                "badge_label": "Contrebombarde 32' Patron",
                "badge_icon": "♛",
                "badge_color": SupporterTier.BADGE_GOLD,
                "min_monthly_cents": 2000,
                "currency": "EUR",
                "bonus_storage_gb": 50,
                "sort_order": 30,
                "description": (
                    "Sustains long-term archival capacity and keeps the concert hall ad-free for all organists."
                ),
                "perks_markdown": (
                    "- **+50 GiB** bonus recording storage quota\n"
                    "- **Contrebombarde 32'** brass-gold patron badge across the platform"
                ),
            },
        ]
        for spec in tier_specs:
            SupporterTier.objects.get_or_create(slug=spec["slug"], defaults=spec)
        return list(SupporterTier.objects.order_by("sort_order", "min_monthly_cents"))

    def _seed_users(self) -> dict[str, User]:
        specs = [
            {
                "username": "admin",
                "email": "admin@virtual-pipe-organ.local",
                "password": "admin12345",
                "first_name": "Site",
                "last_name": "Administrator",
                "role": User.ROLE_ADMIN,
                "trust_level": 2,
                "is_staff": True,
                "is_superuser": True,
                "location": "Leipzig, Germany",
                "bio": "Platform administrator and pipe organ enthusiast.",
                "vpo_setup": "Hauptwerk 8 · Dual-manual MIDI console · RME Babyface Pro FS · Sennheiser HD 650",
                "profile_public_to_guests": True,
            },
            {
                "username": "curator_hans",
                "email": "hans@virtual-pipe-organ.local",
                "password": "organ12345",
                "first_name": "Hans",
                "last_name": "van der Berg",
                "role": User.ROLE_CURATOR,
                "trust_level": 2,
                "is_staff": False,
                "is_superuser": False,
                "location": "Utrecht, Netherlands",
                "bio": "Organist, sample-set archivist, and Baroque/Romantic repertoire curator.",
                "vpo_setup": (
                    "Hauptwerk 8.2 on 64 GB workstation · Custom 4-manual Fatar TP/60LF console with "
                    "30-note AGO concave radiating pedalboard · Motu M4 · Beyerdynamic DT 1990 Pro & Genelec 8030C"
                ),
                "profile_public_to_guests": True,
            },
            {
                "username": "organist_claire",
                "email": "claire@virtual-pipe-organ.local",
                "password": "organ12345",
                "first_name": "Claire",
                "last_name": "Moreau",
                "role": User.ROLE_USER,
                "trust_level": 1,
                "is_staff": False,
                "is_superuser": False,
                "location": "Lyon, France",
                "bio": "Church organist exploring French symphonic repertoire on GrandOrgue and Hauptwerk.",
                "vpo_setup": (
                    "GrandOrgue 3.14 (Linux PipeWire) · 3-manual Johannus MIDI console + 30-note pedalboard · "
                    "Focusrite Scarlett 4i4 · AKG K712 Pro"
                ),
                "profile_public_to_guests": True,
            },
        ]

        result: dict[str, User] = {}
        for spec in specs:
            password = spec["password"]
            defaults = {k: v for k, v in spec.items() if k not in ("username", "password")}
            user, created = User.objects.get_or_create(
                username=spec["username"],
                defaults=defaults,
            )
            if created:
                user.set_password(password)
                user.save(update_fields=["password"])
            else:
                changed: list[str] = []
                for field in ("role", "trust_level", "is_staff", "is_superuser"):
                    if getattr(user, field) != defaults[field]:
                        setattr(user, field, defaults[field])
                        changed.append(field)
                if not user.vpo_setup and defaults.get("vpo_setup"):
                    user.vpo_setup = defaults["vpo_setup"]
                    changed.append("vpo_setup")
                if not user.has_usable_password():
                    user.set_password(password)
                    changed.append("password")
                if changed:
                    user.save(update_fields=changed)
            result[spec["username"]] = user
        return result

    def _seed_composers(self, *, curator: User) -> dict[str, Composer]:
        specs = [
            {
                "key": "bach",
                "name": "Johann Sebastian Bach",
                "sort_name": "Bach, Johann Sebastian",
                "birth_year": 1685,
                "death_year": 1750,
                "nationality": "German",
                "bio": "German Baroque composer and supreme master of organ counterpoint.",
            },
            {
                "key": "franck",
                "name": "César Franck",
                "sort_name": "Franck, César",
                "birth_year": 1822,
                "death_year": 1890,
                "nationality": "Belgian-French",
                "bio": "Titular organist of Sainte-Clotilde in Paris and founder of the French symphonic organ school.",
            },
            {
                "key": "durufle",
                "name": "Maurice Duruflé",
                "sort_name": "Duruflé, Maurice",
                "birth_year": 1902,
                "death_year": 1986,
                "nationality": "French",
                "bio": "French organist and composer celebrated for luminous modal harmonies inspired by Gregorian chant.",
            },
            {
                "key": "buxtehude",
                "name": "Dietrich Buxtehude",
                "sort_name": "Buxtehude, Dietrich",
                "birth_year": 1637,
                "death_year": 1707,
                "nationality": "Danish-German",
                "bio": "Organist at St. Mary's Church in Lübeck and leading figure of the North German organ school.",
            },
            {
                "key": "vierne",
                "name": "Louis Vierne",
                "sort_name": "Vierne, Louis",
                "birth_year": 1870,
                "death_year": 1937,
                "nationality": "French",
                "bio": "Organist of Notre-Dame de Paris and composer of six monumental organ symphonies.",
            },
            {
                "key": "reger",
                "name": "Max Reger",
                "sort_name": "Reger, Max",
                "birth_year": 1873,
                "death_year": 1916,
                "nationality": "German",
                "bio": "Late-Romantic German composer known for dense chromatic polyphony and monumental chorale fantasias.",
            },
        ]

        result: dict[str, Composer] = {}
        for spec in specs:
            key = spec["key"]
            defaults = {k: v for k, v in spec.items() if k not in ("key", "name")}
            defaults["created_by"] = curator
            obj, _ = Composer.objects.get_or_create(name=spec["name"], defaults=defaults)
            result[key] = obj
        return result

    def _seed_period_genres(self) -> dict[str, PeriodGenre]:
        specs = [
            ("Baroque", "Polyphonic works from the 17th and first half of the 18th centuries."),
            ("Romantic", "19th-century symphonic and lyrical organ repertoire."),
            ("Modern", "20th- and 21st-century organ compositions."),
            ("Improvisation", "Spontaneous liturgical and concert organ improvisations."),
            ("Renaissance", "Early keyboard ricercars, tientos, and intabulations."),
        ]
        result: dict[str, PeriodGenre] = {}
        for name, desc in specs:
            obj, _ = PeriodGenre.objects.get_or_create(
                name=name,
                defaults={"description": desc},
            )
            result[name.lower()] = obj
        return result

    def _seed_liturgical_seasons(self) -> dict[str, LiturgicalSeason]:
        names = [
            "Advent",
            "Christmas",
            "Lent",
            "Easter",
            "Pentecost",
            "Ordinary Time",
        ]
        result: dict[str, LiturgicalSeason] = {}
        for name in names:
            obj, _ = LiturgicalSeason.objects.get_or_create(name=name)
            result[name.lower().replace(" ", "_")] = obj
        return result

    def _seed_vpo_software(self) -> dict[str, VPOSoftware]:
        specs = [
            ("hauptwerk", "Hauptwerk", "https://www.hauptwerk.com/"),
            ("grandorgue", "GrandOrgue", "https://github.com/GrandOrgue/grandorgue"),
            ("sweelinq", "Sweelinq", "https://www.sweelinq.com/"),
            ("real_pipe_organ", "Real Pipe Organ", ""),
        ]
        result: dict[str, VPOSoftware] = {}
        for key, name, url in specs:
            obj, _ = VPOSoftware.objects.get_or_create(
                name=name,
                defaults={"website_url": url},
            )
            result[key] = obj
        return result

    def _seed_sample_sets(
        self,
        *,
        curator: User,
        claire: User,
        vpo_software: dict[str, VPOSoftware],
    ) -> dict[str, SampleSet]:
        specs = [
            {
                "key": "rotterdam",
                "name": "Rotterdam Laurenskerk — Marcussen",
                "producer": "Sonus Paradisi",
                "organ_builder": "Marcussen & Søn",
                "location": "St. Laurenskerk, Rotterdam",
                "country": "Netherlands",
                "year_built": 1973,
                "manuals": 4,
                "pedal_keys": 30,
                "stops": 85,
                "ranks": 120,
                "acoustics": SampleSet.Acoustics.WET,
                "is_free": False,
                "official_url": "https://www.sonusparadisi.cz/en/organs/netherlands/rotterdam-laurenskerk-main-organ.html",
                "description": (
                    "### Monumental Dutch Neobarock Main Organ\n\n"
                    "Built by **Marcussen & Søn** in 1973 inside Rotterdam's historic Grote of Sint-Laurenskerk, "
                    "this 4-manual, 85-stop instrument is renowned for its commanding *Hoofdwerk* plenum, "
                    "32' pedal gravitas, and luminous 6-second nave reverberation.\n\n"
                    "- **Divisions:** Hoofdwerk, Rugwerk, Bovenwerk, Chamadewerk, Pedaal\n"
                    "- **Ideal for:** J.S. Bach, Buxtehude, Reger, and grand symphonic transcriptions"
                ),
                "software_keys": ["hauptwerk"],
            },
            {
                "key": "caen",
                "name": "Caen St. Étienne — Cavaillé-Coll",
                "producer": "Sonus Paradisi",
                "organ_builder": "Aristide Cavaillé-Coll",
                "location": "Abbaye aux Hommes (St. Étienne), Caen",
                "country": "France",
                "year_built": 1885,
                "manuals": 3,
                "pedal_keys": 30,
                "stops": 50,
                "ranks": 65,
                "acoustics": SampleSet.Acoustics.WET,
                "is_free": False,
                "official_url": "https://www.sonusparadisi.cz/en/organs/france/caen-st-etienne-sample-set.html",
                "description": (
                    "### Masterpiece of the French Symphonic Organ\n\n"
                    "Completed in 1885 by **Aristide Cavaillé-Coll**, the Caen St. Étienne organ preserves "
                    "its original voicing almost untouched — lush harmonic flutes, shimmering *Voix céleste*, "
                    "and fiery *Récit* reeds blooming in a cavernous abbey acoustic.\n\n"
                    "- **Divisions:** Grand-Orgue, Positif, Récit expressif, Pédale\n"
                    "- **Ideal for:** César Franck, Louis Vierne, Maurice Duruflé, and Charles-Marie Widor"
                ),
                "software_keys": ["hauptwerk"],
            },
            {
                "key": "friesach",
                "name": "Friesach Parish Church",
                "producer": "Piotr Grabowski",
                "organ_builder": "Eisenbarth",
                "location": "St. Bartholomäus, Friesach",
                "country": "Austria",
                "year_built": 2000,
                "manuals": 3,
                "pedal_keys": 30,
                "stops": 43,
                "ranks": 58,
                "acoustics": SampleSet.Acoustics.SEMI_DRY,
                "is_free": True,
                "official_url": "https://piotrgrabowski.pl/friesach/",
                "description": (
                    "### Versatile Free Austrian Concert & Liturgical Organ\n\n"
                    "Sampled by **Piotr Grabowski**, the 2000 **Eisenbarth** instrument in Friesach pairs "
                    "articulate German principals with a warm French-inspired *Schwellwerk*, making it one of "
                    "the most beloved free all-rounders for both GrandOrgue and Hauptwerk.\n\n"
                    "- **Divisions:** Hauptwerk, Positiv, Schwellwerk, Pedal\n"
                    "- **Acoustics:** Balanced semi-dry room clarity (~2.8 s reverberation)"
                ),
                "software_keys": ["hauptwerk", "grandorgue"],
            },
            {
                "key": "burea",
                "name": "Burea Church Organ",
                "producer": "Lars Palo",
                "organ_builder": "Grönlunds Orgelbyggeri",
                "location": "Bureå Church, Skellefteå",
                "country": "Sweden",
                "year_built": 1968,
                "manuals": 3,
                "pedal_keys": 30,
                "stops": 32,
                "ranks": 42,
                "acoustics": SampleSet.Acoustics.DRY,
                "is_free": True,
                "official_url": "https://www.familjenpalo.se/vpo/download/",
                "description": (
                    "### Crisp Dry Scandinavian Sample Set for GrandOrgue\n\n"
                    "Recorded dry by **Lars Palo** from the 1968 **Grönlunds Orgelbyggeri** organ in Bureå, "
                    "Sweden. Its intimate, clear pipe speech is ideal for daily practice, polyphonic "
                    "articulation study, or pairing with custom convolution impulse responses.\n\n"
                    "- **Divisions:** Huvudverk, Svällverk, Öververk, Pedal\n"
                    "- **License:** Free / Creative Commons community sample set"
                ),
                "software_keys": ["grandorgue"],
            },
        ]

        result: dict[str, SampleSet] = {}
        for spec in specs:
            key = spec["key"]
            software_keys = spec["software_keys"]
            defaults = {
                k: v
                for k, v in spec.items()
                if k not in ("key", "name", "producer", "software_keys")
            }
            defaults["created_by"] = curator
            defaults["is_pending_mod"] = False
            obj, _ = SampleSet.objects.get_or_create(
                name=spec["name"],
                producer=spec["producer"],
                defaults=defaults,
            )
            obj.compatible_software.set([vpo_software[sk] for sk in software_keys])
            result[key] = obj

        # Mark Claire as owning Caen & Friesach sample sets (M2M + JSON fallback)
        owned_sets = [result["caen"], result["friesach"]]
        for ss in owned_sets:
            ss.owners.add(claire)
        claire_owned_ids = [str(s.pk) for s in owned_sets]
        if claire.owned_sample_set_ids != claire_owned_ids:
            claire.owned_sample_set_ids = claire_owned_ids
            claire.save(update_fields=["owned_sample_set_ids"])

        return result

    def _seed_recordings(
        self,
        *,
        hans: User,
        claire: User,
        composers: dict[str, Composer],
        periods: dict[str, PeriodGenre],
        seasons: dict[str, LiturgicalSeason],
        vpo_software: dict[str, VPOSoftware],
        sample_sets: dict[str, SampleSet],
    ) -> dict[str, Recording]:
        # Recording 1: Warm 16' + 8' + 5-1/3' + 4' + 3-1/5' + 2-2/3' pipe organ plenum chord
        bach_left = (
            "0.22*sin(2*PI*65.4*t) + 0.16*sin(2*PI*130.8*t) + 0.12*sin(2*PI*196.0*t) "
            "+ 0.12*sin(2*PI*261.6*t) + 0.08*sin(2*PI*329.6*t) + 0.07*sin(2*PI*392.0*t)"
        )
        bach_right = (
            "0.22*sin(2*PI*65.4*t) + 0.16*sin(2*PI*130.9*t) + 0.12*sin(2*PI*196.15*t) "
            "+ 0.12*sin(2*PI*261.8*t) + 0.08*sin(2*PI*329.85*t) + 0.07*sin(2*PI*392.3*t)"
        )

        # Recording 2: French Romantic modal organ chord with gentle Voix céleste shimmer
        durufle_left = (
            "0.20*sin(2*PI*73.4*t) + 0.15*sin(2*PI*146.8*t) + 0.12*sin(2*PI*220.0*t) "
            "+ 0.12*sin(2*PI*293.7*t) + 0.09*sin(2*PI*349.2*t) + 0.08*sin(2*PI*440.0*t)"
        )
        durufle_right = (
            "0.20*sin(2*PI*73.4*t) + 0.15*sin(2*PI*147.0*t) + 0.12*sin(2*PI*220.25*t) "
            "+ 0.12*sin(2*PI*294.0*t) + 0.09*sin(2*PI*349.55*t) + 0.08*sin(2*PI*440.4*t)"
        )

        specs = [
            {
                "key": "bach",
                "uploader": hans,
                "title": "Toccata & Fugue in D minor (Excerpt)",
                "composer": composers["bach"],
                "catalogue_number": "BWV 565",
                "period_genre": periods["baroque"],
                "liturgical_season": seasons["ordinary_time"],
                "vpo_software": vpo_software["hauptwerk"],
                "vpo_software_version": "8.2",
                "sample_set": sample_sets["rotterdam"],
                "acoustics": Recording.ACOUSTICS_WET,
                "is_live_performance": True,
                "registration_notes": (
                    "**Hoofdwerk:** Prestant 16', Octaaf 8', Octaaf 4', Mixtuur VI–VIII, Trompet 8'\n"
                    "**Rugwerk:** Prestant 8', Octaaf 4', Scherp IV–VI (coupled to HW)\n"
                    "**Pedaal:** Prestant 16', Subbas 16', Octaaf 8', Bazuin 16' + HW/Ped"
                ),
                "description": (
                    "A brief Concert Hall acoustic test and plenum study on the Rotterdam Laurenskerk "
                    "Marcussen organ, highlighting the 16' pedal foundation and upper principal chorus "
                    "without any dynamic range compression."
                ),
                "tags": "bach, baroque, marcussen, rotterdam, plenum, toccata",
                "score_url": "https://imslp.org/wiki/Toccata_and_Fugue_in_D_minor,_BWV_565_(Bach,_Johann_Sebastian)",
                "allow_download": True,
                "license": Recording.LICENSE_CC_BY,
                "wav_filename": "bach_toccata_excerpt.wav",
                "left_expr": bach_left,
                "right_expr": bach_right,
            },
            {
                "key": "durufle",
                "uploader": claire,
                "title": "Prélude sur le nom d'Alain (Excerpt)",
                "composer": composers["durufle"],
                "catalogue_number": "Op. 7",
                "period_genre": periods["modern"],
                "liturgical_season": seasons["lent"],
                "vpo_software": vpo_software["grandorgue"],
                "vpo_software_version": "3.14",
                "sample_set": sample_sets["caen"],
                "acoustics": Recording.ACOUSTICS_WET,
                "is_live_performance": True,
                "registration_notes": (
                    "**Récit expressif:** Bourdon 8', Gambe 8', Voix céleste 8', Flûte octaviante 4' (box half-closed)\n"
                    "**Positif:** Flûte harmonique 8', Salicional 8' + Réc/Pos\n"
                    "**Pédale:** Soubasse 16', Basse 8' + Réc/Péd"
                ),
                "description": (
                    "An atmospheric French Romantic registration excerpt inspired by Maurice Duruflé's "
                    "tribute to Jehan Alain, voiced on the Caen St. Étienne Cavaillé-Coll."
                ),
                "tags": "durufle, french-romantic, cavaille-coll, caen, lent, celeste",
                "score_url": "https://imslp.org/wiki/Pr%C3%A9lude_et_Fugue_sur_le_nom_d%27Alain,_Op.7_(Durufl%C3%A9,_Maurice)",
                "allow_download": True,
                "license": Recording.LICENSE_CC_BY_NC,
                "wav_filename": "durufle_prelude_alain_excerpt.wav",
                "left_expr": durufle_left,
                "right_expr": durufle_right,
            },
        ]

        hot_storage = get_hot_storage()
        result: dict[str, Recording] = {}
        enqueued_any = False

        with tempfile.TemporaryDirectory(prefix="vpo_seed_demo_") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)

            for spec in specs:
                rec = Recording.objects.filter(
                    uploader=spec["uploader"],
                    title=spec["title"],
                    deleted_at__isnull=True,
                ).first()
                if rec is None:
                    rec = Recording.objects.create(
                        uploader=spec["uploader"],
                        title=spec["title"],
                        composer=spec["composer"],
                        catalogue_number=spec["catalogue_number"],
                        period_genre=spec["period_genre"],
                        liturgical_season=spec["liturgical_season"],
                        vpo_software=spec["vpo_software"],
                        vpo_software_version=spec["vpo_software_version"],
                        acoustics=spec["acoustics"],
                        is_live_performance=spec["is_live_performance"],
                        registration_notes=spec["registration_notes"],
                        description=spec["description"],
                        tags=spec["tags"],
                        score_url=spec["score_url"],
                        allow_download=spec["allow_download"],
                        license=spec["license"],
                        rights_confirmed=True,
                        status=Recording.STATUS_PROCESSING,
                    )
                rec.sample_sets.add(spec["sample_set"])

                has_opus = rec.media_assets.filter(
                    role=MediaAsset.ROLE_STREAM_OPUS,
                    deleted_at__isnull=True,
                ).exists()
                has_verified_archive = rec.is_archive_verified

                if not (
                    rec.status == Recording.STATUS_PUBLISHED
                    and has_opus
                    and has_verified_archive
                ):
                    wav_path = tmp_dir / spec["wav_filename"]
                    _synthesize_organ_wav(
                        wav_path,
                        left_expr=spec["left_expr"],
                        right_expr=spec["right_expr"],
                        duration_sec=5.0,
                    )
                    wav_sha256 = sha256_file(wav_path)
                    raw_key = f"uploads/{rec.pk}/{spec['wav_filename']}"
                    meta = hot_storage.put_file(
                        raw_key,
                        wav_path,
                        content_type="audio/wav",
                    )
                    raw_asset = MediaAsset.objects.create(
                        recording=rec,
                        role=MediaAsset.ROLE_RAW,
                        storage_tier=MediaAsset.TIER_HOT,
                        storage_backend=hot_storage.backend_name,
                        object_key=raw_key,
                        original_filename=spec["wav_filename"],
                        mime_type="audio/wav",
                        size_bytes=meta.size_bytes,
                        sha256=wav_sha256,
                    )
                    TranscodeJob.objects.create(
                        recording=rec,
                        job_type=TranscodeJob.JOB_TRANSCODE,
                        status=TranscodeJob.STATUS_QUEUED,
                        payload={"raw_asset_id": str(raw_asset.id)},
                    )
                    enqueued_any = True

                result[spec["key"]] = rec

        if enqueued_any:
            processed = 0
            while run_once(worker_id="seed_demo"):
                processed += 1
            self.stdout.write(f"Processed {processed} media pipeline job(s) synchronously.")

        for key, rec in result.items():
            rec.refresh_from_db()
            if rec.status != Recording.STATUS_PUBLISHED:
                raise CommandError(
                    f"Demo recording '{rec.title}' did not reach published status (status={rec.status})."
                )
            if not rec.is_archive_verified:
                raise CommandError(
                    f"Demo recording '{rec.title}' does not have a verified FLAC cold archive."
                )
            result[key] = rec

        return result

    def _seed_recording_replies(
        self,
        *,
        topic: ForumTopic,
        hans: User,
        claire: User,
    ) -> int:
        created_count = 0

        reply_d0_body = (
            "The 16' pedal foundation on the Rotterdam Marcussen sounds wonderfully anchored in this acoustic! "
            "Did you use the rear or front perspective mix for the Hoofdwerk principals?"
        )
        reply_d0, created = _ensure_forum_reply(topic, claire, reply_d0_body, parent=None)
        if created:
            created_count += 1

        reply_d1_body = (
            "Thanks Claire! I blended about **70% front perspective** with **30% diffuse rear** so the "
            "articulation stays clear while keeping the full St. Laurenskerk bloom. "
            "No EQ or compression — straight out of Hauptwerk at 48 kHz."
        )
        reply_d1, created = _ensure_forum_reply(topic, hans, reply_d1_body, parent=reply_d0)
        if created:
            created_count += 1

        reply_d2_body = (
            "That 70/30 blend works brilliantly. I'm going to try a similar balance on Caen St. Étienne "
            "for my next Duruflé study — the un-compressed EBU R128 loudness display makes comparing levels so easy."
        )
        _, created = _ensure_forum_reply(topic, claire, reply_d2_body, parent=reply_d1)
        if created:
            created_count += 1

        return created_count

    def _seed_general_forum_topic(
        self,
        *,
        categories: dict[str, ForumCategory],
        hans: User,
        claire: User,
    ) -> ForumTopic:
        category = categories.get("general-organ-music-talk") or ForumCategory.objects.order_by("position").first()
        title = "Welcome to Virtual Pipe Organ — Share Your VPO Console & Favorite Sample Sets!"
        topic = ForumTopic.objects.filter(
            category=category,
            title=title,
            deleted_at__isnull=True,
        ).first()

        opening_body = (
            "Welcome to the **Virtual Pipe Organ** Concert Hall and organ community!\n\n"
            "Introduce yourself below and tell us:\n"
            "1. Which VPO software (Hauptwerk, GrandOrgue, Sweelinq) or real pipe organ you play\n"
            "2. Your favorite sample sets and acoustic preferences (dry, semi-dry, wet, or surround)\n"
            "3. What repertoire you are currently practicing"
        )
        if topic is None:
            topic = ForumTopic.objects.create(
                category=category,
                title=title,
                author=hans,
                is_pinned=True,
                post_count=0,
                last_post_at=timezone.now(),
            )
            opening_post = ForumPost.objects.create(
                topic=topic,
                parent=None,
                depth=0,
                author=hans,
                body_markdown=opening_body,
            )
            ForumTopic.objects.filter(pk=topic.pk).update(
                post_count=1,
                last_post_at=opening_post.created_at,
            )
            topic.post_count = 1
            topic.last_post_at = opening_post.created_at

        opening_post = topic.posts.filter(parent__isnull=True, deleted_at__isnull=True).order_by("created_at").first()
        _ensure_forum_reply(
            topic,
            claire,
            (
                "Hello everyone! I'm Claire in Lyon, playing a 3-manual Johannus MIDI console on "
                "**GrandOrgue 3.14**. Currently alternating between **Friesach** for Bach practice and "
                "**Caen St. Étienne** for Franck and Duruflé."
            ),
            parent=opening_post,
        )
        return topic

    def _seed_reactions(
        self,
        *,
        admin_user: User,
        hans: User,
        claire: User,
        rec_bach: Recording,
        rec_durufle: Recording,
        sample_sets: dict[str, SampleSet],
        bach_topic: ForumTopic,
    ) -> int:
        added = 0
        targets = [
            (claire, Reaction.TARGET_RECORDING, rec_bach, "applause"),
            (claire, Reaction.TARGET_RECORDING, rec_bach, "heart"),
            (admin_user, Reaction.TARGET_RECORDING, rec_bach, "plus_one"),
            (hans, Reaction.TARGET_RECORDING, rec_durufle, "applause"),
            (hans, Reaction.TARGET_RECORDING, rec_durufle, "heart"),
            (admin_user, Reaction.TARGET_RECORDING, rec_durufle, "plus_one"),
            (claire, Reaction.TARGET_SAMPLE_SET, sample_sets["caen"], "heart"),
            (hans, Reaction.TARGET_SAMPLE_SET, sample_sets["rotterdam"], "plus_one"),
        ]
        first_reply = bach_topic.posts.filter(depth=1, deleted_at__isnull=True).first()
        if first_reply is not None:
            targets.append((claire, Reaction.TARGET_FORUM_POST, first_reply, "plus_one"))
            targets.append((admin_user, Reaction.TARGET_FORUM_POST, first_reply, "applause"))

        for user, target_type, target_obj, code in targets:
            if _ensure_reaction(user, target_type, target_obj, code):
                added += 1
        return added

    def _seed_recital(
        self,
        *,
        curator: User,
        rec_bach: Recording,
        rec_durufle: Recording,
    ) -> Recital:
        recital, _ = Recital.objects.get_or_create(
            curator=curator,
            title="Northern Baroque & French Symphonic Evening",
            defaults={
                "description": (
                    "A paired two-instrument showcase contrasting Dutch Neobarock clarity on the "
                    "Rotterdam Marcussen with French symphonic warmth on the Caen Cavaillé-Coll."
                ),
                "is_public": True,
            },
        )
        RecitalItem.objects.get_or_create(
            recital=recital,
            recording=rec_bach,
            defaults={
                "position": 1,
                "movement_label": "I. Toccata & Fugue in D minor (Plenum Study)",
            },
        )
        RecitalItem.objects.get_or_create(
            recital=recital,
            recording=rec_durufle,
            defaults={
                "position": 2,
                "movement_label": "II. Prélude sur le nom d'Alain (Meditation)",
            },
        )
        return recital

    def _seed_playlist(
        self,
        *,
        owner: User,
        rec_bach: Recording,
        rec_durufle: Recording,
    ) -> Playlist:
        playlist, _ = Playlist.objects.get_or_create(
            owner=owner,
            title="Cathedral Acoustics Favorites",
            defaults={
                "description": "Wet-acoustic virtual pipe organ recordings for evening headphone listening.",
                "is_public": True,
            },
        )
        PlaylistItem.objects.get_or_create(
            playlist=playlist,
            recording=rec_durufle,
            defaults={"position": 1},
        )
        PlaylistItem.objects.get_or_create(
            playlist=playlist,
            recording=rec_bach,
            defaults={"position": 2},
        )
        return playlist

    def _seed_direct_message(self, *, sender: User, recipient: User) -> bool:
        subject = "Welcome to Virtual Pipe Organ & Caen registration notes"
        if DirectMessage.objects.filter(
            sender=sender,
            recipient=recipient,
            subject=subject,
        ).exists():
            return False

        dm, err = send_direct_message(
            sender=sender,
            recipient=recipient,
            subject=subject,
            body_markdown=(
                "Hi Claire,\n\n"
                "Loved your **Prélude sur le nom d'Alain** excerpt on Caen St. Étienne! "
                "I included it alongside my Rotterdam Marcussen study in the *Northern Baroque & "
                "French Symphonic Evening* recital.\n\n"
                "Let me know if you'd like to collaborate on a full Lenten recital next month.\n\n"
                "Best,\nHans"
            ),
        )
        if dm is None:
            raise CommandError(f"Failed seeding sample direct message: {err}")
        return True

    def _print_summary(
        self,
        *,
        site_config: SiteConfig,
        reaction_types,
        categories: dict[str, ForumCategory],
        composers: dict[str, Composer],
        periods: dict[str, PeriodGenre],
        seasons: dict[str, LiturgicalSeason],
        vpo_software: dict[str, VPOSoftware],
        sample_sets: dict[str, SampleSet],
        recordings: list[Recording],
        general_topic: ForumTopic,
        nested_created: int,
        reactions_added: int,
        recital: Recital,
        playlist: Playlist,
        dm_created: bool,
        supporter_tiers: list[SupporterTier],
    ) -> None:
        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"=== {site_config.site_name} Demo Seed Complete ==="))
        self.stdout.write(
            f"Catalog: {len(composers)} composers · {len(periods)} periods · "
            f"{len(seasons)} liturgical seasons · {len(vpo_software)} VPO platforms · "
            f"{len(sample_sets)} organ sample sets · {len(supporter_tiers)} supporter tiers"
        )
        self.stdout.write(
            f"Community: {len(categories)} forum categories · {len(reaction_types)} reaction types · "
            f"general topic '{general_topic.title}' · {nested_created} new nested replies · "
            f"{reactions_added} new reactions · DM {'created' if dm_created else 'already present'}"
        )
        self.stdout.write(
            f"Collections: Recital '{recital.title}' ({recital.items.count()} items) · "
            f"Playlist '{playlist.title}' ({playlist.items.count()} items)"
        )
        self.stdout.write("")
        self.stdout.write("Published Demo Recordings:")
        for rec in recordings:
            opus = rec.media_assets.filter(role=MediaAsset.ROLE_STREAM_OPUS, deleted_at__isnull=True).first()
            aac = rec.media_assets.filter(role=MediaAsset.ROLE_STREAM_AAC, deleted_at__isnull=True).first()
            flac = rec.media_assets.filter(
                role=MediaAsset.ROLE_ARCHIVE_FLAC,
                archive_verified=True,
                deleted_at__isnull=True,
            ).first()
            lufs_str = f"{rec.integrated_lufs:.1f} LUFS" if rec.integrated_lufs is not None else "n/a"
            self.stdout.write(
                f"  - {rec.title} ({rec.composer_display}) | {rec.duration_sec}s | {lufs_str} | "
                f"peaks={len(rec.waveform_peaks or [])} | "
                f"Opus={'ok' if opus else 'missing'} | AAC={'ok' if aac else 'missing'} | "
                f"FLAC archive={'verified (' + flac.object_key + ')' if flac else 'missing'}"
            )

        self.stdout.write("")
        self.stdout.write("Demo Accounts:")
        self.stdout.write("  - admin           | admin@virtual-pipe-organ.local  | admin12345 | admin (TL2, staff/superuser)")
        self.stdout.write("  - curator_hans    | hans@virtual-pipe-organ.local   | organ12345 | curator (TL2)")
        self.stdout.write("  - organist_claire | claire@virtual-pipe-organ.local | organ12345 | user (TL1)")
        self.stdout.write("")
