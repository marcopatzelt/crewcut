"""Cards: one decision, one yes. Approving a file approves exactly that version (sha256 at the time of the card)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

from . import brand, config, db, events, ledger, paths

KINDS = ("topic", "title", "proof", "script", "mix", "preview", "final", "thumbnail", "publish", "spend", "rule",
         "profile", "other", "motion-plan", "style-frame", "template", "baseline")
MOTION_KINDS = ("motion-plan", "style-frame", "template", "baseline")   # what a yes does: crewcut/motion/cards.py


class RightsError(PermissionError):
    pass


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _resolve_file(episode: str | None, file: str | None) -> Path | None:
    if not file:
        return None
    base = paths.episode_dir(episode) if episode and not episode.startswith("_") else paths.studio_root()
    p = Path(file)
    if p.is_absolute():
        p = p.resolve()
        root = paths.studio_root().resolve()
        if root not in p.parents:
            raise ValueError("a card can only show files inside the studio folder")
        return p
    return paths.inside(base, file)


def propose(episode: str | None, step: str | None, kind: str, title: str, body: str = "", file: str | None = None,
            options: list[str] | None = None, data: dict | None = None, identity: str | None = None,
            preview: str | None = None, job: int | None = None) -> dict:
    if kind not in KINDS:
        raise ValueError(f"unknown card kind {kind}; use one of {', '.join(KINDS)}")
    identity = identity or os.environ.get("CREWCUT_IDENTITY")
    job = job or (int(os.environ["CREWCUT_JOB"]) if os.environ.get("CREWCUT_JOB", "").isdigit() else None)
    digest = None
    if kind == "style-frame":
        from .motion import quality
        quality.check_card({"episode": episode, "data": data or {}, "file": file}, submit=True)
    p = _resolve_file(episode, file)
    if p is not None:
        if not p.is_file():
            raise FileNotFoundError(f"card file not found: {file}")
        digest = sha256(p)
    if kind == "publish" and episode and episode != "_onboarding" and not standing("shorts"):
        from . import episodes
        try:
            if episodes.read(episode).get("kind") == "short":
                data = {**(data or {}), "standing_offer": True}  # the quiet second button on a Short's card
        except FileNotFoundError:
            pass
    if kind in ("preview", "final") and p is not None and episode and episode != "_onboarding":
        from .cut import tilt
        tilt.gate(paths.episode_dir(episode), p)   # raises tilt.Tilted: the declared roll correction is not in it
    if p is not None and episode and not episode.startswith("_"):
        from .cut import speechgate
        if kind in speechgate.settings()["kinds"]:
            # raises speechgate.Blocked: not checked yet, or a double take or a clipped word; the Editor gets the list
            gate = speechgate.require(episode, p, digest, job=job)
            if not gate.get("skipped"):
                data = {**(data or {}), "speech_gate": {k: gate.get(k) for k in ("pass", "fails", "review", "checked",
                                                                                   "allowed") if gate.get(k) is not None}}
    if kind == "title" and episode and not episode.startswith("_"):
        from . import titlepairs
        titlepairs.require(episode, options)   # raises titlepairs.Unchecked: a pair the test reverses, or unchecked
    if kind == "script" and p is not None and p.suffix.lower() in (".md", ".txt"):
        _require_story(episode, p)  # raises spoken.Unspeakable: marks that do not read aloud, no story plan, a list
    if kind == "script" and episode and not episode.startswith("_"):
        from . import stylegate
        script = p if p is not None and p.suffix.lower() in (".md", ".txt") else None
        gate = stylegate.require(episode, script, what="go to the user")  # raises stylegate.Blocked: it fails
        data = {**(data or {}), "style_gate": stylegate.summary(gate)}
        if gate["mode"] == "warn" and not gate["pass"] and not gate.get("skipped"):
            events.emit("log", episode=episode, text=stylegate.short_line(gate) + " (the gate only warns)")
    if episode and episode != "_onboarding":
        from . import humanize
        hz = humanize.for_card(paths.episode_dir(episode), kind, file)  # raises humanize.Missing for a script card
        if hz:
            data = {**(data or {}), "humanizer": hz}
    cid = db.insert("cards", episode=episode, step=step, kind=kind, identity=identity, title=title, body=body,
                    file=file, sha256=digest, preview=preview, options=options or [], data=data or {},
                    status="open", created=db.now(), job=job)
    if episode:
        db.insert("messages", at=db.now(), episode=episode, author=identity or "showrunner", text=title, card=cid,
                  job=job)
    card = get(cid)
    events.emit("card", episode=episode, identity=identity, text=title, data=view(card))
    if job:
        j = db.get("jobs", job) or {}
        if j.get("status") == "running":
            # the run goes on (checks, its last words): it stays visible as running and ends as waiting (queue.py)
            db.update("jobs", job, doing=f"Asked you: {title}"[:200])
        else:
            db.update("jobs", job, status="waiting", doing=f"Waiting for your yes: {title}")
        from .conductor import queue
        j = queue.get(job)
        if j:
            events.emit("activity", episode=episode, identity=identity, data=queue.job_view(j))
    return card


def _require_story(episode: str | None, p: Path) -> None:
    """A script reaches the user only when every word of its teleprompter text reads aloud and, for a long video,
    when it is told as one story: a story plan below the --- line and no strong list smell (crewcut.spoken)."""
    from . import cuesheet, spoken
    text = p.read_text(encoding="utf-8")
    if cuesheet.is_cue_sheet(p, text):
        # a cue sheet is a list by design: its fixed lines must read aloud, its form must parse; the bullets are cue
        # words the speaker turns into speech, and the style gate's Critic judges them
        sheet = cuesheet.parse(text)
        if sheet.errors:
            raise spoken.Unspeakable(f"{p.name} is not a readable cue sheet: " + "; ".join(sheet.errors[:6]))
        spoken.require_speakable("\n\n".join(x.spoken for _, x in sheet.fixed_lines()), p.name)
        return
    spoken.require_speakable(text, p.name)
    short = False
    if episode and episode != "_onboarding":
        from . import episodes
        try:
            short = episodes.read(episode).get("kind") == "short"
        except FileNotFoundError:
            short = False
    if short:
        return
    from . import cta
    errors = [f["text"] for f in spoken.story(text, ask_end=cta.ask_end() or None) if f["level"] == "error"]
    if errors:
        raise spoken.Unspeakable(f"{p.name} reads like a list, not one story. " + " ".join(errors)
                                 + " Have the Critic do the story pass (skills/script, step Story critic) first.")


def get(card_id: int) -> dict | None:
    return db.get("cards", card_id)


def view(card: dict) -> dict:
    """A card as the UI sees it: plus the URL of its file."""
    out = dict(card)
    if card.get("file"):
        out["file_url"] = f"/api/files/{card.get('episode') or '_onboarding'}/{card['file']}"
    return out


def list_cards(episode: str | None = None, status: str | None = None) -> list[dict]:
    q, args = "SELECT * FROM cards WHERE 1=1", []
    if episode:
        q += " AND episode = ?"
        args.append(episode)
    if status:
        q += " AND status = ?"
        args.append(status)
    with db.conn() as c:
        return db.rows(c.execute(q + " ORDER BY id", args))


def decide(card_id: int, accepted: bool, choice: int | None = None, reason: str | None = None) -> dict:
    card = get(card_id)
    if card is None:
        raise KeyError(f"no card {card_id}")
    if card["status"] != "open":
        return card
    if accepted and card.get("sha256"):
        p = _resolve_file(card["episode"], card["file"])
        if p is None or not p.is_file() or sha256(p) != card["sha256"]:
            raise ValueError("The file changed after this card was made. Approving it would approve something you did "
                             "not see; the agent makes a new version and a new card.")
    if accepted and card["options"] and choice is not None and not 0 <= choice < len(card["options"]):
        raise ValueError("choice out of range")
    if accepted and card["kind"] in MOTION_KINDS:
        from .motion import cards as motion_cards
        motion_cards.precheck(card)
    if accepted and card["kind"] in ("preview", "final"):
        from .motion import quality
        quality.check_animations(card["episode"], card)
    if accepted and card["kind"] == "script" and card.get("episode") and not card["episode"].startswith("_"):
        _style_gate_at_yes(card)   # raises stylegate.Blocked; the card then goes back to the Writer
    db.update("cards", card_id, status="accepted" if accepted else "declined", choice=choice, reason=reason,
              decided_at=db.now())
    card = get(card_id)
    if accepted and card["kind"] == "rule":
        _write_rule(card)
    if card["kind"] in MOTION_KINDS:
        from .motion import cards as motion_cards
        motion_cards.on_decided(card)
    if accepted and card["kind"] == "publish" and choice == 1 and (card.get("data") or {}).get("standing_offer"):
        grant_standing("shorts", card)
    if card.get("job"):
        j = db.get("jobs", card["job"])
        if j and j["status"] == "waiting":
            db.update("jobs", card["job"], status="done", ended=j.get("ended") or db.now(),
                      doing="Answered: " + ("yes" if accepted else "change requested"))
            from .conductor import queue
            events.emit("activity", episode=card["episode"], identity=card["identity"],
                        data=queue.job_view(queue.get(card["job"])))
    events.emit("card", episode=card["episode"], identity=card["identity"], text=card["title"], data=view(card))
    from .conductor import flow  # late import: the conductor reacts to the answer (next step, new version, ...)
    flow.on_card_decided(card)
    return card


def _style_gate_at_yes(card: dict) -> None:
    """A yes on a script card checks the style gate once more (the Critic's answers or the rules may have changed since
    the card). A failing script does not move on: the card is declined with the findings, the Writer gets them, and
    Blocked tells the caller."""
    from . import stylegate
    p = _resolve_file(card["episode"], card.get("file"))
    script = p if p is not None and p.suffix.lower() in (".md", ".txt") else None
    try:
        stylegate.require(card["episode"], script, what="go to recording")
    except stylegate.Blocked as e:
        db.update("cards", card["id"], data={**(card.get("data") or {}),
                                             "style_gate_refused": stylegate.summary(e.verdict)})
        decide(card["id"], False, reason="The style check fails at the yes: " + stylegate.text(e.verdict))
        raise stylegate.Blocked(f"{e} The card went back to the Writer with these findings.", e.verdict) from None


def wait(card_id: int, timeout: float | None = None, every: float = 2.0) -> str:
    """Block until the card is decided. Returns accepted, declined or expired (timeout)."""
    def check():
        c = get(card_id)
        return c["status"] if c and c["status"] != "open" else None
    st = db.wait_until(check, timeout=timeout, every=every)
    return st or "expired"


# ---- standing approval (Shorts only, never the default) -------------------------------------------------------------
# The user may say once "publish Shorts without asking" (or press the second button on a Short's publish card). It
# covers only Shorts, only after the Critic's Short check found 0 errors, only without third-party material, and not
# the first Short after the style pack changed. Every Short still goes up private first, is read back, and only then
# becomes public or scheduled. Each use is logged as an accepted publish card with the package checksum.
STANDING_KEY = "standing:{scope}"


def pack_fingerprint() -> str:
    h = hashlib.sha256()
    base = paths.brand_dir()
    for p in sorted(base.glob("*.json")):
        h.update(p.name.encode())
        h.update(p.read_bytes())
    return h.hexdigest()[:16]


def standing(scope: str = "shorts") -> dict | None:
    import json
    raw = db.kv_get(STANDING_KEY.format(scope=scope))
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def grant_standing(scope: str, card: dict | None = None) -> dict:
    import json
    s = {"scope": scope, "since": db.now(), "card": (card or {}).get("id"), "pack": pack_fingerprint()}
    db.kv_set(STANDING_KEY.format(scope=scope), json.dumps(s))
    events.emit("log", text=f"Standing approval for {scope} switched on")
    return s


def revoke_standing(scope: str = "shorts") -> None:
    db.kv_set(STANDING_KEY.format(scope=scope), "")
    events.emit("log", text=f"Standing approval for {scope} switched off")


def standing_covers(episode: str, pkg: dict) -> tuple[bool, str]:
    """(covered, why not) for publishing this Short under the standing approval."""
    from . import episodes
    s = standing("shorts")
    if not s:
        return False, "no standing approval"
    p = episodes.read(episode)
    if p.get("kind") != "short":
        return False, "only Shorts are covered; long videos always need a card"
    if pkg.get("third_party"):
        return False, "the Short contains material or a person from someone else"
    if s.get("pack") != pack_fingerprint():
        return False, "the style pack changed since the standing approval: this first Short needs a card"
    check = short_check_result(episode)
    if check is None:
        return False, "the Critic's Short check has not run on this version"
    if check:
        return False, f"the Critic's Short check found {check} error(s)"
    return True, ""


def short_check_result(episode: str) -> int | None:
    """Errors in the newest Short check report (review/short-check-*.json), or None when there is none."""
    import json
    rev = paths.episode_dir(episode) / "review"
    reps = sorted(rev.glob("short-check*.json"), key=lambda q: q.stat().st_mtime) if rev.is_dir() else []
    if not reps:
        return None
    try:
        d = json.loads(reps[-1].read_text(encoding="utf-8"))
    except ValueError:
        return None
    errs = d.get("errors")
    return len(errs) if isinstance(errs, list) else int(errs or 0)


def accept_under_standing(episode: str, package_rel: str) -> dict:
    """Record a publish under the standing approval as an accepted card for exactly this package (for the log)."""
    p = _resolve_file(episode, package_rel)
    card = propose(episode, "upload", "publish", "Published under your standing approval", file=package_rel,
                   data={"standing": True}, identity="publisher")
    db.update("cards", card["id"], status="accepted", decided_at=db.now(),
              reason="standing approval for Shorts", sha256=sha256(p) if p else None)
    return get(card["id"])


# ---- rules ---------------------------------------------------------------------------------------------------------
def ensure_user_pack() -> Path:
    """Create studio/brand from the neutral pack the first time something user-owned is written."""
    dst = paths.user_brand_dir()
    if not (dst / "brand.json").is_file():
        src = paths.neutral_pack_dir()
        dst.mkdir(parents=True, exist_ok=True)
        for item in src.iterdir():
            target = dst / item.name
            if target.exists():
                continue
            if item.is_dir():
                shutil.copytree(item, target)
            else:
                shutil.copy2(item, target)
    return dst


def _write_rule(card: dict) -> None:
    data = card.get("data") or {}
    step, rule, source = data.get("step") or card.get("step"), data.get("rule"), data.get("source", "")
    if not (step and rule):
        return
    d = ensure_user_pack() / "rules"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{Path(step).name}.md"
    text = p.read_text(encoding="utf-8") if p.is_file() else f"# Rules for {step}\n\n"
    if not text.endswith("\n"):
        text += "\n"
    date = datetime.now(UTC).strftime("%Y-%m-%d")
    p.write_text(text + brand.format_rule(date, rule, source) + "\n", encoding="utf-8")


def propose_rule(step: str, rule: str, source: str, episode: str | None = None, identity: str | None = None) -> dict:
    return propose(episode, step, "rule", f"New rule for {step}: {rule}", body=f"Source: {source}",
                   data={"step": step, "rule": rule, "source": source}, identity=identity)


# ---- rights and money ----------------------------------------------------------------------------------------------
def require_right(right: str, identity: str | None = None) -> None:
    """Raise RightsError if the running identity may not do this. A human at the command line (no identity) may."""
    from . import team
    identity = identity or os.environ.get("CREWCUT_IDENTITY")
    if not identity:
        return
    if identity == "showrunner" and os.environ.get("CREWCUT_CREW_MODE") == "subagents":
        # one session holds the whole crew; the plugin's guard hook checks the subagent (agent_type). Money and
        # publishing stay gated below by the cards, checksums and caps in any mode.
        return
    ident = team.get(identity)
    if ident is None or not ident.get(f"may_{right}", False):
        raise RightsError(f"{identity} may not {right}. Ask the crew member who may (see team/README.md).")


def budget_for(episode: str | None, purpose: str | None = None) -> float:
    """Sum of accepted spend budgets for this episode (or for no episode)."""
    total = 0.0
    for c in list_cards(episode=episode, status="accepted"):
        if c["kind"] == "spend" and (not purpose or not (c.get("data") or {}).get("purpose")
                                      or c["data"]["purpose"] == purpose):
            total += float((c.get("data") or {}).get("budget_usd", 0) or 0)
    return round(total, 4)


def spent_for(episode: str | None, purpose: str | None = None) -> float:
    """Costs belonging to this purpose; unclassified costs remain conservatively charged."""
    if not episode:
        return 0.0
    if not purpose:
        return ledger.totals(episode).get("episode_usd", 0.0)
    with db.conn() as c:
        rows = c.execute("SELECT c.amount_usd, r.detail FROM costs c LEFT JOIN rentals r "
                         "ON c.ref = 'vast:' || r.instance AND c.episode = r.episode "
                         "WHERE c.episode = ?", (episode,)).fetchall()
    total = 0.0
    for row in rows:
        detail = json.loads(row["detail"] or "{}")
        if not detail.get("purpose") or detail["purpose"] == purpose:
            total += float(row["amount_usd"])
    return round(total, 4)


def require_spend(episode: str | None, amount_usd: float, title: str, body: str = "", data: dict | None = None,
                  identity: str | None = None, reserved_usd: float = 0.0,
                  total_reserved_usd: float | None = None) -> tuple[bool, int | None, str]:
    """Is this spend covered? Returns (ok, card_id, reason).

    ok when the month cap has room and the episode's accepted budget covers what was spent, what is reserved by
    running rentals and the new amount. Otherwise a spend card is proposed (unless the month cap blocks it).
    """
    require_right("spend", identity)
    amount_usd = float(amount_usd)
    total_reserved = reserved_usd if total_reserved_usd is None else total_reserved_usd
    if ledger.month_left() - total_reserved < amount_usd:
        return False, None, (f"The month cap of ${ledger.month_cap():.2f} is reached or too close. Renting stops. "
                             "Raise money.cap_month_usd in studio/config/crewcut.toml to continue.")
    purpose = (data or {}).get("purpose")
    spent = spent_for(episode, purpose)
    total_fits = spent_for(episode) + total_reserved + amount_usd <= budget_for(episode) + 1e-9
    if total_fits and spent + reserved_usd + amount_usd <= budget_for(episode, purpose) + 1e-9:
        return True, None, "inside the approved budget"
    default_budget = float(config.get("crewcut", "money.default_episode_budget_usd", 5.0))
    cap = (data or {}).get("cap_usd")
    budget = round(max(amount_usd, float(cap) if cap else min(default_budget, ledger.month_left())), 2)
    d = {**(data or {}), "amount_usd": round(amount_usd, 4), "budget_usd": budget}
    card = propose(episode, (data or {}).get("step"), "spend", title, body=body, data=d, identity=identity)
    return False, card["id"], "waiting for a yes on the spend card"
