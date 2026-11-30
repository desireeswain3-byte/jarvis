"""Model client and offline router. Standard library only.

With ANTHROPIC_API_KEY set, the model decides between conversation and tools.
Without it, routing falls back to scoring the question against the files, and
the UI shows a MODEL MISSING badge. That is not the model talking.
"""
import datetime
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

import data
import memory
import tools

ROOT = Path(__file__).resolve().parent.parent
API_DEFAULT = "https://api.anthropic.com"


def api_url():
    # ANTHROPIC_BASE_URL lets tests point at a local stand-in. Unset means the real API.
    return os.environ.get("ANTHROPIC_BASE_URL", API_DEFAULT).rstrip("/") + "/v1/messages"
MAX_ROUNDS = 5


class ModelUnavailable(Exception):
    pass


def key():
    return os.environ.get("ANTHROPIC_API_KEY", "").strip()


def full_model():
    """The bigger everyday model. Used when the quick one is switched off or fails."""
    return os.environ.get("JARVIS_MODEL", "claude-sonnet-5-5").strip()


def quick_model():
    """The fast model for everyday questions, so he answers in a second or two. JARVIS_QUICK_MODEL=off goes back to JARVIS_MODEL."""
    m = os.environ.get("JARVIS_QUICK_MODEL", "claude-haiku-5-5").strip()
    return "" if m.lower() in ("", "off", "no", "0") else m


def model_name():
    return quick_model() or full_model()


def available():
    return bool(key())


def part_of_day(now=None):
    """(name, greeting) for the local time on this Mac. From 10pm to 5am it is Good night."""
    h = (now or datetime.datetime.now()).hour
    if 5 <= h < 12:
        return "morning", "Good morning"
    if 12 <= h < 17:
        return "afternoon", "Good afternoon"
    if 17 <= h < 22:
        return "evening", "Good evening"
    return "night", "Good night"


def build_system(wiring=None):
    parts = [(Path(__file__).parent / "prompt.md").read_text(encoding="utf-8")]
    claude_md = ROOT / "CLAUDE.md"
    if claude_md.exists():
        parts.append("## Who you are working for (CLAUDE.md)\n" + claude_md.read_text(encoding="utf-8"))
    me_md = ROOT / "ME.md"  # her private details; ignored by git, never uploaded
    if me_md.exists():
        parts.append("## About her (ME.md, private)\n" + me_md.read_text(encoding="utf-8"))
    mem = memory.listing()[:30]
    if mem:
        parts.append("## Remembered facts (memory/)\n" + "\n".join("- %s: %s" % (m["file"], m["text"]) for m in mem))
    steady = "\n\n".join(parts)
    parts = []
    if wiring:
        parts.append("## Your live setup right now\n" + "\n".join("- %s: %s" % (k, v) for k, v in wiring.items()))
    now = datetime.datetime.now()
    name, greet = part_of_day(now)
    parts.append("## Context\nToday is %s. The local time is %s, which is %s. Mode: %s.\nGreeting for now: \"%s, Madam Swain\". If she is going to bed or signing off, say \"Good night, Madam Swain\"." % (
        now.strftime("%A %d %B %Y"), now.strftime("%I:%M %p").lstrip("0"), name, "demo data, invented" if data.is_demo() else "real data", greet))
    # The steady part (instructions, tools, memory) is cached by the model for a few minutes, so it is not re-read on every question.
    # The time and live setup change, so they come after the cache point.
    return [{"type": "text", "text": steady, "cache_control": {"type": "ephemeral"}}, {"type": "text", "text": "\n\n".join(parts)}]


DEEP = re.compile(r"\b(think (?:hard|harder|deeply|carefully|it through)|deep (?:dive|research|mode|think)|research (?:this|that|it) (?:properly|thoroughly|deeply|in depth)|in[- ]depth|take your time|dig deep(?:er)?|be thorough|thorough(?:ly)? research)\b", re.I)
DEEP_SYSTEM = """## Think hard mode (on for this question)
She asked you to think hard, so take the time to get it right. Use as many tool calls as you need: search the web, then read_page the most useful results (two to five pages from good sources), check her own files with search_brain, and compare what you find. Prefer primary and recent sources, say when sources disagree, and never invent numbers or links.
Answer in two parts. First, 2 to 4 short spoken sentences with the bottom line, in your usual voice. Then a line that is exactly ---DETAIL--- and then the full answer for the screen: clear sections, the reasoning, the numbers, and a short Sources list with the page titles and links you actually read. No em dashes or en dashes."""


def deep_model():
    return os.environ.get("JARVIS_DEEP_MODEL", "claude-opus-5-5").strip()


def is_deep(text):
    return os.environ.get("DEEP_MODE", "on").strip().lower() not in ("off", "no", "0") and bool(DEEP.search(text or ""))


def _post(body, timeout=90):
    req = urllib.request.Request(
        api_url(), data=json.dumps(body).encode(), method="POST",
        headers={"x-api-key": key(), "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read()[:200].decode("utf-8", "replace")
        raise ModelUnavailable("Model API returned %d. %s" % (e.code, detail))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise ModelUnavailable("Could not reach the model: %s" % e)


def _post_stream(body, on_text, timeout=60):
    """Same answer as _post, but read as it is written. Each piece of text is handed to on_text straight away,
    so he can start speaking the first sentence while the rest is still coming."""
    body = dict(body, stream=True)
    req = urllib.request.Request(
        api_url(), data=json.dumps(body).encode(), method="POST",
        headers={"x-api-key": key(), "anthropic-version": "2023-06-01", "content-type": "application/json", "accept": "text/event-stream"})
    blocks, partial, stop = {}, {}, None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except ValueError:
                    continue
                t = ev.get("type")
                if t == "content_block_start":
                    blocks[ev["index"]] = dict(ev.get("content_block") or {})
                    if blocks[ev["index"]].get("type") == "tool_use":
                        partial[ev["index"]] = ""
                elif t == "content_block_delta":
                    i, d = ev.get("index"), ev.get("delta") or {}
                    b = blocks.setdefault(i, {"type": "text", "text": ""})
                    if d.get("type") == "text_delta":
                        b["text"] = b.get("text", "") + d.get("text", "")
                        if d.get("text"):
                            on_text(d["text"])
                    elif d.get("type") == "input_json_delta":
                        partial[i] = partial.get(i, "") + d.get("partial_json", "")
                    elif d.get("type") == "thinking_delta":
                        # the model's private thinking has to be sent back whole on the next step, or the API refuses
                        b["thinking"] = b.get("thinking", "") + d.get("thinking", "")
                    elif d.get("type") == "signature_delta":
                        b["signature"] = b.get("signature", "") + d.get("signature", "")
                elif t == "message_delta":
                    stop = (ev.get("delta") or {}).get("stop_reason") or stop
                elif t == "error":
                    raise ModelUnavailable("Model API error: %s" % str(ev.get("error"))[:200])
    except urllib.error.HTTPError as e:
        detail = e.read()[:200].decode("utf-8", "replace")
        raise ModelUnavailable("Model API returned %d. %s" % (e.code, detail))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ModelUnavailable("Could not reach the model: %s" % e)
    for i, js in partial.items():
        try:
            blocks[i]["input"] = json.loads(js) if js.strip() else {}
        except ValueError:
            blocks[i]["input"] = {}
    content = [blocks[i] for i in sorted(blocks)]
    # an empty thinking block would be refused when sent back, so drop it
    content = [b for b in content if not (b.get("type") == "thinking" and not b.get("thinking"))]
    return {"content": content, "stop_reason": stop}


def _screen_block(screen):
    """What the page is showing, as data. Text on screen can come from files or mail, so it is untrusted."""
    try:
        body = json.dumps(screen, ensure_ascii=False, indent=1)[:7000]
    except (TypeError, ValueError):
        return ""
    return tools.wrap_data("screen", body) + "\n"


def converse(text, history, toolbox, screen=None, image=None, wiring=None, on_text=None):
    """on_text, when given, receives the spoken words as they are written (not used for think hard answers)."""
    deep = is_deep(text)
    streamed = []

    def heard(t):
        streamed.append(t)
        on_text(t)

    def ask_model(b, timeout):
        if on_text and not deep:
            return _post_stream(b, heard, timeout=timeout)
        return _post(b, timeout=timeout)
    system = build_system(wiring)
    if deep:
        system = system + [{"type": "text", "text": DEEP_SYSTEM}]
    user = [{"type": "text", "text": (_screen_block(screen) if screen else "") + text}]
    if image:
        user.insert(0, {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": image.split(",", 1)[1]}})
        user[-1]["text"] = "(A screenshot of the person's screen is attached, taken just now.)\n" + user[-1]["text"]
    msgs = list(history) + [{"role": "user", "content": user}]
    cards, used, says, refresh, actions = [], [], {}, False, []
    reply = ""
    model = deep_model() if deep else model_name()
    for _ in range(14 if deep else MAX_ROUNDS):
        body = {"model": model, "max_tokens": 4000 if deep else 700, "system": system, "tools": tools.TOOL_SCHEMAS, "messages": msgs}
        try:
            r = ask_model(body, 300 if deep else 60)
        except ModelUnavailable:
            # If the quick model is unavailable or errors, answer with the bigger model instead of failing.
            # Not once he has started speaking, or he would say it twice.
            if deep or model == full_model() or streamed:
                raise
            model = body["model"] = full_model()
            r = ask_model(body, 90)
        content = r.get("content", [])
        msgs.append({"role": "assistant", "content": content})
        if r.get("stop_reason") != "tool_use":
            reply = "".join(b.get("text", "") for b in content if b.get("type") == "text").strip()
            break
        results = []
        for b in content:
            if b.get("type") != "tool_use":
                continue
            out = toolbox.run(b["name"], b.get("input", {}))
            if out.get("card"):
                cards.append(out["card"])
            actions.extend(out.get("actions", []))
            used.append(b["name"])
            says[b["name"]] = out["say"]
            refresh = refresh or bool(out.get("refresh"))
            payload = out["facts"][:13000] + ("\nDraft spoken line (reuse or tighten): " + out["say"] if out["say"] else "\nNothing to say aloud. The screen already shows the result.")
            results.append({"type": "tool_result", "tool_use_id": b["id"], "content": payload})
        msgs.append({"role": "user", "content": results})
    if not reply:
        reply = says.get(used[-1], "") if used else "I have nothing to add."
    if deep:
        reply, report = _split_report(reply, text)
        if report:
            cards.append(report)
            refresh = True
    # Guardrail in code: a memory write is always said out loud.
    if "remember" in says and "memory" not in reply.lower():
        reply = says["remember"] + " " + reply
        if streamed:
            on_text(" " + says["remember"])
    return {"reply": reply, "cards": cards, "tools": used, "refresh": refresh, "actions": actions, "spoken": "".join(streamed).strip()}


def _split_report(reply, question):
    """Think hard answers: the short part is spoken, the full part goes on screen and is saved in memory/deep."""
    if "---DETAIL---" not in reply:
        if len(reply) < 700:
            return reply, None
        spoken, detail = " ".join(re.split(r"(?<=[.!?])\s+", reply)[:3]), reply
    else:
        spoken, detail = [x.strip() for x in reply.split("---DETAIL---", 1)]
    title = " ".join(question.split())[:80]
    try:
        d = memory.MEM / "deep"
        d.mkdir(parents=True, exist_ok=True)
        day = datetime.date.today().isoformat()
        slug = "-".join(re.sub(r"[^a-z0-9 ]+", "", title.lower()).split()[:7]) or "answer"
        path = d / ("%s-%s.md" % (day, slug))
        path.write_text("---\ndate: %s\ntype: deep-answer\n---\n# %s\n\n%s\n" % (day, title, detail), encoding="utf-8")
        saved = "deep/" + path.name
    except OSError:
        saved = ""
    return spoken, {"kind": "report", "title": title, "text": detail, "saved": saved}


# ---------- offline routing: score the question against the files ----------
GREET = re.compile(r"^\s*(hi|hello|hey|yo|good (morning|afternoon|evening|night))\b", re.I)
HEAR = re.compile(r"(can|could) you hear me|are you (there|listening)|^\s*(test|testing)\b|check(ing)? (one|1)", re.I)
ADDRESS = re.compile(r"^\s*(?:(?:hi|hello|hey|yo|ok|okay|jarvis|good (?:morning|afternoon|evening))\b[,!.]*\s*)+", re.I)
THANKS = re.compile(r"^\s*(thanks|thank you|cheers|ta)\b", re.I)
ORDER = re.compile(r"^\s*(?:please\s+)?(buy|sell)\s+\$?(\d+(?:\.\d+)?)(?:\s+dollars?)?(?:\s+(?:worth\s+)?of)?\s+(?:shares\s+of\s+)?([A-Za-z]{1,5})\b", re.I)
BROKER = re.compile(r"\b(broker (?:status|account|balance)|my (?:positions|portfolio)|account (?:balance|status)|how(?:'s| is) my (?:account|portfolio))\b", re.I)
TRADING = re.compile(r"\b(circuit breaker|cash sweep|sweep|trading|trade pipeline|trading vault)\b", re.I)
WELL = re.compile(r"\b(quote of the day|focus (?:stream|music|audio|sounds?)|spa (?:relaxation|stream|music|audio)|relaxation (?:stream|music)|stop (?:the )?(?:audio|music|stream)|(?:tea|hydration) reminder|wellness|ambience)\b", re.I)
BRIEF = re.compile(r"\b(brief me|briefing|what'?s on today|my calendar|what slipped)\b", re.I)
PLAN = re.compile(r"\b(plan (my |the )?day|plan today|what should i do today)\b", re.I)
INBOX = re.compile(r"\b(inbox|my email|my mail|unread)\b", re.I)
REMEMBER = re.compile(r"^\s*remember( that)?[:,]?\s+(.+)", re.I | re.S)
WEB = re.compile(r"^\s*(look up|research|search the web for|google)\s+(.+)", re.I | re.S)
SHOW = re.compile(r"^\s*(?:please\s+|can you\s+|could you\s+)?(?:show|open|pull up|bring up|display|put up|find|load|let me see|i want to see|can i see)\b(?:\s+me)?\s+(.+?)[.!?]*\s*$", re.I | re.S)
CLOSE = re.compile(r"^\s*(?:please\s+)?(close|dismiss|hide|clear|put away|get rid of|shut)\b(?:\s+(?:that|this|it|the (?:note|card|cards|window|panel|file|doc|document|screen)|everything|all|the screen))?\s*(?:please)?[.!]?\s*$", re.I)
BACK = re.compile(r"^\s*(?:please\s+)?(?:go\s+)?(back|forward)(?:\s+one)?\s*[.!]?\s*$|^\s*(previous|next)\s+(?:note|one|page)\s*[.!]?\s*$", re.I)
SCROLLY = re.compile(r"\bscroll\b|^\s*(?:page\s+)?(?:up|down)\s*[.!]?\s*$|\bpage (?:up|down)\b|\bto the (?:top|bottom)\b|\bback to the top\b|\ball the way (?:up|down)\b|\b(?:go|move|keep going|head) (?:up|down)\b", re.I)
LAYERY = re.compile(r"\b(?:(?:to|in|at|on) the (?:front|back)\b|in front\b|foreground|background|behind|middle layer|(?:bring|come|step|stay|move|go|get|send|put)\b.*\b(?:forward|front|back layer)\b|send (?:yourself|him|jarvis)\b.*\bback)", re.I)
ORBY = re.compile(r"^\s*(?:please\s+)?(?:(?:can|could) you\s+)?(?:move|go|slide|come|get|swing|float|drift|head|step)\b.*\b(left|right|top|bottom|center|centre|middle|corner|away|aside|back|home|here|out of the way|near|beside)\b", re.I)


def offline(text, history, toolbox):
    out = _offline(text, history, toolbox)
    out.setdefault("actions", [])
    return out


def _offline(text, history, toolbox):
    def tool(name, **kw):
        out = toolbox.run(name, kw)
        return {"reply": out["say"], "cards": [out["card"]] if out.get("card") else [], "tools": [name],
                "refresh": bool(out.get("refresh")), "actions": out.get("actions", [])}

    if HEAR.search(text):
        return {"reply": "Yes, I can hear you. The model is offline, so I'm limited.", "cards": [], "tools": [], "refresh": False}
    rest = ADDRESS.sub("", text).strip()
    if re.match(r"^\s*(?:(?:ok|okay|alright|right)[, ]+)?(good ?night|night night|nighty night|i'?m (?:going|off) to (?:bed|sleep)|heading to bed)\b", text, re.I):
        return {"reply": "Good night, Madam Swain.", "cards": [], "tools": [], "refresh": False}
    if GREET.search(text) and not rest:
        return {"reply": "%s, Madam Swain! The model is offline, but I can still search your files." % part_of_day()[1], "cards": [], "tools": [], "refresh": False}
    if rest:
        text = rest  # "Hey Jarvis, pull up X" routes as "pull up X"
    if THANKS.search(text):
        return {"reply": "Any time.", "cards": [], "tools": [], "refresh": False}
    m = CLOSE.match(text)
    if m:
        every = re.search(r"\b(clear|everything|all|the screen)\b", text, re.I)
        return tool("close_screen", what="all" if every else "top")
    m = BACK.match(text)
    if m:
        word = (m.group(1) or m.group(2) or "").lower()
        return tool("go_back", direction="forward" if word in ("forward", "next") else "back")
    mv = re.match(r"^\s*(?:please\s+)?(?:(?:can|could) you\s+)?(?:find|search(?: for)?|pull up|play|show)(?: me)?(?: a| some| the)?\s+(?:youtube\s+)?videos?\s+(?:on|about|of|for)\s+(.+)$", text, re.I) or \
        re.match(r"^\s*(?:please\s+)?play\s+(?:a\s+)?(?:youtube\s+)?(?:video\s+)?(?:of|on|about)\s+(.+)$", text, re.I)
    if mv:
        return tool("find_videos", query=mv.group(1).strip(" .?"))
    mw = re.match(r"^\s*(?:please\s+)?(?:watch|summari[sz]e)\s+(?:this\s+|that\s+)?(?:video\s+)?(https?://\S+)", text, re.I)
    if mw:
        return tool("watch_video", video=mw.group(1))
    ms = re.search(r"\b(trading|vault|markets?|charts?|desk|notes?|main|center|centre|home|first|second|other|right|left)\s+(?:screen|monitor|display|window)\b", text, re.I)
    if ms and re.search(r"\b(come|go|move|get|bring|appear|jump|head|over|here|show up|be on|meet)\b|jarvis", text, re.I) and not re.search(r"\b(close|open|scroll|show me|what)\b", text, re.I):
        return tool("move_screen", screen=ms.group(1).lower())
    if LAYERY.search(text) and re.search(r"\b(?:you|yourself|him|jarvis|orb)\b|^\s*(?:please\s+)?(?:come|step|stay|go|move|bring|send)", text, re.I) and not re.search(r"\b(?:note|page|card|screen|window)\b", text, re.I):
        low = text.lower()
        lay = "middle" if "middle" in low else "back" if re.search(r"\bback\b|behind|background", low) else "front"
        return tool("orb_layer", layer=lay)
    if ORBY.match(text) and not re.match(r"^\s*(?:please\s+)?go\b", text, re.I):
        return tool("move_orb", where=text)
    if SCROLLY.search(text):
        low = text.lower()
        if re.search(r"\btop\b|all the way up", low):
            d = "top"
        elif re.search(r"\bbottom\b|all the way down", low):
            d = "bottom"
        elif re.search(r"\bup\b", low):
            d = "up"
        else:
            d = "down"
        amt = "some"
        if re.search(r"a little|a bit|slightly|\bbit\b", low):
            amt = "little"
        elif re.search(r"a lot|\bfar\b|way more|much", low):
            amt = "lot"
        elif re.search(r"\bpage\b|screen ?full", low):
            amt = "page"
        return tool("scroll_screen", direction=d, amount=amt)
    if ORBY.match(text):
        return tool("move_orb", where=text)
    m = REMEMBER.match(text)
    if m:
        return tool("remember", fact=m.group(2).strip())
    mo = ORDER.match(text)
    if mo:
        return tool("broker", action="propose", side=mo.group(1).lower(), amount=float(mo.group(2)), symbol=mo.group(3).upper())
    mb = BROKER.search(text)
    if mb:
        return tool("broker", action="positions" if "position" in mb.group(1).lower() or "portfolio" in mb.group(1).lower() else "status")
    if TRADING.search(text):
        amt = re.search(r"\$?\s*(\d+(?:\.\d+)?)", text)
        low = text.lower()
        if amt and re.search(r"\b(change|set|make|raise|lower|update|to)\b", low) and "breaker" in low:
            return tool("trading", action="set_breaker", amount=float(amt.group(1)))
        if amt and re.search(r"\b(change|set|make|raise|lower|update|to)\b", low) and "sweep" in low:
            return tool("trading", action="set_sweep", amount=float(amt.group(1)))
        return tool("trading", action="status" if re.search(r"\bstatus\b", low) else "show")
    mw = WELL.search(text)
    if mw:
        w = mw.group(1).lower()
        act = "focus" if w.startswith("focus") else "spa" if w.startswith(("spa", "relaxation")) else "stop" if w.startswith("stop") else "tea" if ("tea" in w or "hydration" in w) else "quote"
        return tool("wellness", action=act)
    if PLAN.search(text):
        return tool("plan_day")
    if BRIEF.search(text):
        return tool("brief_me")
    if INBOX.search(text):
        return tool("read_inbox")
    m = WEB.match(text)
    if m:
        return tool("research_web", query=m.group(2).strip())
    m = SHOW.match(text)
    if m:
        return tool("show_on_screen", what=m.group(1).strip())
    hits = toolbox.vault.search(text, 3)
    if hits and hits[0]["coverage"] >= 0.5 and hits[0]["score"] >= 1.5:
        return tool("search_brain", query=text)
    return {"reply": "Model's offline, so I can't reason about that. Nothing in the files either.", "cards": [], "tools": [], "refresh": False}
