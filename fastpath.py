"""Local reflex layer: instant deterministic routing for simple commands and curated Lab flows.

Every fast-path step still executes as a REAL mouse/keyboard action via Computer.execute, and risky
steps (like Send) still go through the same assess_risk + approval gate.  Anything not confidently
matched returns None and falls through to the vision planner.
"""
from __future__ import annotations

import re
from urllib.parse import quote_plus, urlparse

from computer import normalize_url


def _clean_goal(goal: str) -> str:
    return re.sub(r"\s+", " ", str(goal or "").strip())


def _lab_url(lab_base: str, path: str) -> str:
    return lab_base.rstrip("/") + path


def _unwrap_quotes(v: str) -> str:
    v = str(v or "").strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"', "“", "”", "‘", "’"):
        return v[1:-1].strip()
    return v


def _parse_open_target(raw: str, lab_base: str) -> tuple[str, str] | None:
    """Return (url, human label) for pure 'open X' style goals, else None."""
    target = _unwrap_quotes(str(raw or "").strip().rstrip(".!?").strip())
    if not target or len(target) > 300:
        return None
    low = re.sub(r"\s+", " ", target).strip().lower()
    # Reject anything with extra clauses like "... and then ...".
    if re.search(r"\b(and|then|after that|click|type|write|press|find|tell|report|scroll|compose)\b", low):
        return None
    key = re.sub(r"^(?:the|my|our|your)\s+", "", low)
    key = re.sub(r"\s+(?:app|application|page|website|site|window|tab)$", "", key).strip()
    key = re.sub(r"^the\s+", "", key).strip()

    lab_map = {
        "2048": "/lab/2048.html", "2048 game": "/lab/2048.html", "play 2048": "/lab/2048.html",
        "mail": "/lab/mail.html", "email": "/lab/mail.html", "e-mail": "/lab/mail.html",
        "inbox": "/lab/mail.html", "local mail": "/lab/mail.html", "mailbox": "/lab/mail.html",
        "notes": "/lab/notes.html", "note": "/lab/notes.html", "notebook": "/lab/notes.html",
        "local notes": "/lab/notes.html",
        "lab": "/lab/", "lab home": "/lab/", "home": "/lab/", "basejump lab": "/lab/", "basejump": "/lab/", "skydive lab": "/lab/",
    }
    if key in lab_map:
        path = lab_map[key]
        pretty = {"2048": "2048", "mail": "Mail", "inbox": "Mail", "email": "Mail", "e-mail": "Mail",
                  "mailbox": "Mail", "local mail": "Mail", "notes": "Notes", "note": "Notes",
                  "notebook": "Notes", "local notes": "Notes"}.get(key, "Lab home")
        return _lab_url(lab_base, path), pretty

    sites = {
        "wikipedia": "https://en.wikipedia.org/wiki/Main_Page",
        "google": "https://www.google.com/",
        "google maps": "https://maps.google.com/",
        "maps": "https://maps.google.com/",
        "gmail": "https://mail.google.com/",
        "youtube": "https://www.youtube.com/",
        "github": "https://github.com/",
        "reddit": "https://www.reddit.com/",
        "twitter": "https://x.com/",
        "x": "https://x.com/",
        "amazon": "https://www.amazon.com/",
        "openai": "https://openai.com/",
        "chatgpt": "https://chatgpt.com/",
        "example": "https://example.com/",
    }
    if key in sites:
        return sites[key], target

    # Explicit URL or domain name (e.g. wikipedia.org, https://example.com/path).
    if re.match(r"^https?://", target, re.I) or re.match(r"^[\w.-]+\.[a-zA-Z]{2,}(?:[/:?#].*)?$", target):
        url = normalize_url(target)
        if url:
            host = urlparse(url).netloc or url
            return url, host

    # Single bare site name that is not a known app: try a web search? No, leave to planner.
    return None


def _parse_scroll(g: str, lab_base: str) -> dict | None:
    m = re.match(r"^(?:please\s+)?(?:scroll|page)\s+(?P<dir>down|up)(?:\s+(?:by\s+)?(?P<amt>\d+)(?:\s*(?:px|pixels))?)?(?:\s+(?:a bit|a little|some))?[.!?]*$", g, re.I)
    if m:
        amt = int(m.group("amt")) if m.group("amt") else 480
        amt = max(40, min(5000, amt))
        dy = amt if m.group("dir").lower() == "down" else -amt
        return {
            "name": "scroll",
            "steps": [{"type": "scroll", "x": 704, "y": 388, "dy": dy}],
            "summary_value": f"Scrolled {'down' if dy > 0 else 'up'} {amt} px.",
        }
    m = re.match(r"^(?:please\s+)?scroll\s+to\s+(?:the\s+)?(?P<pos>top|bottom)[.!?]*$", g, re.I)
    if m:
        down = m.group("pos").lower() == "bottom"
        return {
            "name": "scroll",
            "steps": [{"type": "scroll", "x": 704, "y": 388, "dy": 1400 if down else -1400}],
            "summary_value": f"Scrolled to the {'bottom' if down else 'top'}.",
        }
    return None


def _plan_2048(g: str, lab_base: str) -> dict | None:
    if not re.search(r"\b2048\b", g, re.I):
        return None
    # Questions/explanations about 2048 should go to the vision planner, not execute moves.
    if re.search(r"\b(how to|how do i|explain|what does|why|meaning of)\b", g, re.I):
        return None
    dirs = [d.lower() for d in re.findall(r"\b(left|right|up|down)\b", g, re.I)]
    if not dirs or len(dirs) > 30:
        return None
    if not re.search(r"\b(new game|arrow|move|moves|play|score|game|press|swipe|slide)\b", g, re.I):
        return None
    # Require an actual move sequence: 2+ directions, or an explicit imperative single move/press.
    if len(dirs) < 2 and not re.search(
        r"\b(?:press|move|slide|swipe|send)\s+(?:the\s+)?(?:arrow\s+)?(?:key\s+)?(?:left|right|up|down)\b", g, re.I
    ):
        return None
    steps: list[dict] = [{"type": "navigate", "url": _lab_url(lab_base, "/lab/2048.html")}]
    used_new_game = bool(re.search(r"\bnew game\b", g, re.I))
    if used_new_game:
        steps.append({"type": "click_selector", "selector": "#new-game"})
    keymap = {"left": "ArrowLeft", "right": "ArrowRight", "up": "ArrowUp", "down": "ArrowDown"}
    for d in dirs:
        steps.append({"type": "key", "key": keymap[d]})
    verify_js = """() => {
      const score = (document.getElementById('score')?.textContent || document.body.dataset.score || '0').trim();
      const moves = (document.getElementById('moves')?.textContent || '0').trim();
      const status = (document.getElementById('status')?.textContent || '').trim();
      return {score, moves, status, hasBoard: !!document.getElementById('board')};
    }"""

    def summary(vals: dict) -> str:
        score = str((vals or {}).get("score") or "0").strip()
        moves = str((vals or {}).get("moves") or "0").strip()
        status = str((vals or {}).get("status") or "").strip()
        lead = "Opened 2048, clicked New Game, then" if used_new_game else "Opened 2048 and"
        text = f"{lead} made {len(dirs)} arrow move{'s' if len(dirs) != 1 else ''} ({', '.join(dirs)}). Score: {score} after {moves} move{'s' if moves != '1' else ''}."
        if status and "game over" in status.lower():
            text += f" {status}"
        return text

    return {"name": "lab_2048", "steps": steps, "verify_js": verify_js, "verify_key": "hasBoard", "summary_fn": summary}


def _plan_mail(g: str, lab_base: str) -> dict | None:
    if not re.search(r"\b(mail|email|e-mail)\b", g, re.I) or not re.search(r"\b(compose|send|write)\b", g, re.I):
        return None
    to_m = re.search(
        r"\b(?:e-?mail|mail|message)\s+to\s+(?P<to>[^,;.\n]+?)(?=\s+(?:with|about|regarding|and|then)\b|[.;]|$)",
        g, re.I,
    )
    subj_m = re.search(r"\bsubject(?:\s+line)?\s*(?:is|of|:|-)?\s*([\"'“])(?P<v>.+?)[\"'”]", g, re.I)
    body_m = re.search(
        r"\b(?:message|body|saying|say|write)\s*(?:with(?:\s+the)?\s+text\s*)?[:\-]?\s*([\"'“])(?P<v>.+?)[\"'”]",
        g, re.I,
    )
    if not (to_m and subj_m and body_m):
        return None
    to = _unwrap_quotes(to_m.group("to")).strip(" ,.;:")
    subject = _unwrap_quotes(subj_m.group("v")).strip()
    body = _unwrap_quotes(body_m.group("v")).strip()
    if not to or not subject or not body or len(to) > 120 or len(subject) > 180 or len(body) > 2500:
        return None
    steps: list[dict] = [
        {"type": "navigate", "url": _lab_url(lab_base, "/lab/mail.html")},
        {"type": "click_selector", "selector": "#compose-btn"},
        {"type": "select_contact", "text": to, "fallback_selector": "#to"},
        {"type": "fill_selector", "selector": "#subject", "text": subject},
        {"type": "fill_selector", "selector": "#body", "text": body},
        {"type": "click_selector", "selector": "#send-btn"},
    ]
    verify_js = """() => ({
      sent: document.body.dataset.sent === 'true',
      toast: (document.querySelector('#toast')?.dataset?.sentTo) || '',
      sentSubject: (document.querySelector('#toast')?.dataset?.sentSubject) || '',
      error: (document.getElementById('error')?.textContent || '').trim(),
      outbox: (document.querySelector('#outbox-count')?.textContent || '').trim(),
    })"""

    def summary(vals: dict) -> str:
        vals = vals or {}
        if not vals.get("sent"):
            err = vals.get("error") or "the send did not complete"
            return f"Tried to send the email to {to}, but {err}."
        sent_to = vals.get("toast") or to
        sent_subj = vals.get("sentSubject") or subject
        extra = f" Outbox now has {vals.get('outbox')} messages." if vals.get("outbox") else ""
        return f"Sent an email to {sent_to} with subject '{sent_subj}', saved in the local Outbox.{extra}"

    return {
        "name": "lab_mail", "steps": steps, "verify_js": verify_js,
        "verify_key": "sent", "verify_timeout_ms": 1800, "summary_fn": summary,
    }


def plan_fast_task(goal: str, lab_base: str) -> dict | None:
    """Return an instant local plan for well-understood goals, or None to use the vision planner."""
    g = _clean_goal(goal)
    if not g or len(g) > 2000:
        return None

    # Pure navigation / open commands.
    m = re.match(
        r"^(?:please\s+|can you\s+|could you\s+)?(?:open|go\s+to|go\s+to\s+the|navigate\s+to|visit|launch|show\s+me)\s+(?P<target>.+?)[.!?]*$",
        g, re.I,
    )
    if m:
        parsed = _parse_open_target(m.group("target"), lab_base)
        if parsed:
            url, pretty = parsed
            return {
                "name": "open_url",
                "steps": [{"type": "navigate", "url": url}],
                "summary_value": f"Opened {pretty}.",
            }

    # Browser tab management (open / switch / close real tabs).
    m = re.match(r"^(?:please\s+)?(?:open|create)\s+(?:a\s+|an\s+)?new\s+tab(?:\s+(?:with|to|at|showing|for|on|opening)\s+(?P<url>.+?))?[.!?]*$", g, re.I)
    if m:
        url = _unwrap_quotes((m.group("url") or "").strip())
        if not url or not re.search(r"\b(and|then)\b", url, re.I):
            step = {"type": "new_tab"}
            if url:
                step["url"] = url
            return {"name": "new_tab", "steps": [step],
                    "summary_value": f"Opened a new tab for {url}." if url else "Opened a new tab."}

    ordinals = {
        "first": 1, "1st": 1, "one": 1, "second": 2, "2nd": 2, "two": 2,
        "third": 3, "3rd": 3, "three": 3, "fourth": 4, "4th": 4, "four": 4,
        "fifth": 5, "5th": 5, "five": 5, "sixth": 6, "6th": 6, "six": 6,
        "seventh": 7, "7th": 7, "seven": 7, "eighth": 8, "8th": 8, "eight": 8,
        "ninth": 9, "9th": 9, "nine": 9, "tenth": 10, "10th": 10, "ten": 10,
    }
    rel_words = {"next": "next", "previous": "prev", "prev": "prev", "last": "last"}

    m = re.match(r"^(?:please\s+)?(?:switch|go|change|move|jump)\s+(?:back\s+|over\s+)?to\s+(?P<spec>.+?)[.!?]*$", g, re.I)
    if m:
        spec = m.group("spec").strip().strip("'\"")
        core = re.sub(r"\s+tab$", "", spec, flags=re.I).strip()
        core = re.sub(r"^the\s+", "", core, flags=re.I).strip()
        core = re.sub(r"^tab\s*#?\s*", "", core, flags=re.I).strip()
        low = core.lower()
        if low in ordinals:
            return {"name": "switch_tab", "steps": [{"type": "switch_tab", "index": ordinals[low]}],
                    "summary_value": f"Switched to tab {ordinals[low]}."}
        if re.fullmatch(r"#?\d+", low):
            idx = int(low.lstrip("#"))
            if 1 <= idx <= 30:
                return {"name": "switch_tab", "steps": [{"type": "switch_tab", "index": idx}],
                        "summary_value": f"Switched to tab {idx}."}
        if low in rel_words:
            return {"name": "switch_tab", "steps": [{"type": "switch_tab", "relative": rel_words[low]}],
                    "summary_value": f"Switched to the {core} tab."}
        if core and len(core) <= 80 and re.search(r"\btab\b", g, re.I):
            return {"name": "switch_tab", "steps": [{"type": "switch_tab", "title": core}],
                    "summary_value": f"Switched to the {core} tab."}

    m = re.match(r"^(?:please\s+)?close\s+(?:(?P<spec1>.+?)\s+tab|tab\s+(?P<spec2>.+?))[.!?]*$", g, re.I)
    if m:
        spec = (m.group("spec1") or m.group("spec2") or "").strip().strip("'\"")
        core = re.sub(r"^the\s+", "", spec, flags=re.I).strip()
        low = core.lower()
        step = None
        if low in ("current", "this", "active", "current browser", "this browser"):
            step = {"type": "close_tab"}
        elif low in ordinals:
            step = {"type": "close_tab", "index": ordinals[low]}
        elif re.fullmatch(r"#?\d+", low):
            step = {"type": "close_tab", "index": int(low.lstrip("#"))}
        elif core and len(core) <= 80:
            step = {"type": "close_tab", "title": core}
        if step:
            return {"name": "close_tab", "steps": [step], "summary_value": "Closed the browser tab."}

    # Web search in the real browser.
    m = re.match(r"^(?:please\s+)?(?:search(?:\s+the\s+web)?\s+for|google)\s+(?P<q>.+?)[.!?]*$", g, re.I)
    if m and len(m.group("q").strip()) <= 300:
        q = m.group("q").strip().strip("'\"")
        if q:
            url = "https://www.google.com/search?q=" + quote_plus(q)
            return {
                "name": "web_search",
                "steps": [{"type": "navigate", "url": url}],
                "summary_value": f'Searched the web for "{q}".',
            }

    # History / reload.
    if re.match(r"^(?:please\s+)?(?:go\s+)?back(?:\s+one\s+page)?[.!?]*$", g, re.I):
        return {"name": "back", "steps": [{"type": "go_back"}], "summary_value": "Went back to the previous page."}
    if re.match(r"^(?:please\s+)?(?:reload|refresh)(?:\s+(?:the\s+)?(?:page|tab))?[.!?]*$", g, re.I):
        return {"name": "reload", "steps": [{"type": "reload"}], "summary_value": "Reloaded the page."}

    # Lab 2048 fast macro (real click + real arrow keys, verified from the live DOM).
    plan = _plan_2048(g, lab_base)
    if plan:
        return plan

    # Lab Mail fast macro (real clicks/typing; Send still goes through the approval gate).
    plan = _plan_mail(g, lab_base)
    if plan:
        return plan

    # Scrolling.
    plan = _parse_scroll(g, lab_base)
    if plan:
        return plan

    return None
