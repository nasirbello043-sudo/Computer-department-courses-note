"""Generates course outlines and lessons with Groq and saves them as JSON in /courses.
courses.txt: one course per line, e.g.  Calculus I [maths] [long] | extra notes
  [maths] = formulas written in LaTeX      [long] = longer, multi-part lessons
Lessons with calculations teach like a lecture note: worked examples sit INSIDE the sections, right after the idea they use.
site/knowledge.json (all courses and lessons in short form) is rebuilt on every run for the Study AI page.
Conic sections and parametric curves are drawn exactly by this script (SVG files in courses/images), not by an AI.
syllabi/<course-id>.txt may list the lessons as "1. Title | what it covers": they are then used exactly as written.
Optional syllabus: save it as syllabi/<course-name-with-dashes>.txt and the lessons follow it.
Keys: the GROQ_API_KEY secret may hold several keys separated by commas.
Models: set MODELS (comma separated) to change the fallback order.
Safe to re-run: finished lessons are skipped and half-written long lessons are resumed."""
import base64, html, json, math, os, random, re, shutil, sys, time, urllib.request, urllib.error
from fractions import Fraction
from pdfcourse import build_pdf
import texbook  # LaTeX route for PDF courses (writers 4-6)  # [PDF] courses are written as PDF books
from migrate import migrate as migrate_old_courses


def names(*envs, default=""):
    for n in envs:
        v = os.environ.get(n, "").strip()
        if v:
            return [x for x in re.split(r"[\s,]+", v) if x]
    return [x for x in re.split(r"[\s,]+", default) if x]


KEYS = names("GROQ_API_KEYS", "GROQ_API_KEY")
MODELS = names("MODELS", "MODEL", default="openai/gpt-oss-120b")
if not KEYS:
    sys.exit("No Groq key found. Add the GROQ_API_KEY secret.")
dead = set()
COOL = {}  # slot -> time it may be used again after a slow reply (short pause, not a permanent block)
BUDGET = int(os.environ.get("TOKEN_BUDGET", "1000000"))
TPM = int(os.environ.get("TOKENS_PER_MINUTE", "7000"))  # pacing under the per-minute limit
PER_COURSE = int(os.environ.get("LESSONS_PER_COURSE", "10"))
MAX_MIN = int(os.environ.get("MAX_MINUTES", "45"))  # stop early so the results always get saved
URL = "https://api.groq.com/openai/v1/chat/completions"
NV_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
NV_KEY = os.environ.get("NVIDIA_API_KEY", "").strip()  # fallback when every Groq slot has hit its daily limit
NV_MODELS = names("NVIDIA_MODELS", default="mistralai/mistral-large-2-instruct google/gemma-4-31b-it moonshotai/kimi-k2.6")
URLS = {"groq": URL, "nvidia": NV_URL}
SLOTS = [("groq", m, k) for m in MODELS for k in KEYS]  # tried in order; a slot is dropped when its daily limit is hit
if NV_KEY:
    SLOTS += [("nvidia", m, NV_KEY) for m in NV_MODELS]  # used only after every Groq slot is used up

SYSTEM = ("You write clear, accurate course material for secondary-school and early-university students. "
          "Use simple English, concrete examples and short paragraphs. Never invent facts.")
MATH_TEXT = "Write all maths in LaTeX inside $...$ (inline) or $$...$$ (display). "
MATH_JSON = ("In this JSON reply write maths in plain text only (x^2, sqrt(x), a/b, pi, integral of f(x) dx) "
             "and do not use LaTeX or backslashes. ")

OUTLINE = ('Course: "{t}". Notes: {n}\nGive an ordered outline of exactly {k} lessons that teach this course '
           'from basics to confident use. Reply as {{"lessons": [{{"title": str, "focus": "what it covers"}}]}}')
OUTLINE_SYL = ('Course: "{t}". Below is the official syllabus. Turn it into an ordered list of lessons that covers EVERY '
               'topic in it, in its order. Split big topics into several lessons and merge tiny ones.\nSYLLABUS:\n{s}\n'
               'Reply as {{"lessons": [{{"title": str, "focus": "the syllabus points this lesson must cover"}}]}}')
SHAPE = ('"key_terms": [{{"term": str, "meaning": str}}], "quiz": [{{"q": str, "options": [4 strings], '
         '"answer": index 0-3, "why": "one sentence"}}], "flashcards": [{{"front": str, "back": str}}]')
LESSON = ('Course: "{t}". Write lesson {i} of {k}: "{l}". It must cover: {f}\nOther lessons: {o}\n{m}'
          'Reply as JSON with exactly these keys: {{"title": str, "summary": "2 sentences", '
          '"sections": [{{"heading": str, "body": "2-3 short paragraphs separated by \\n\\n", "code": "optional example or empty string"}}] '
          '(3 to 4 sections), ' + SHAPE + '}} with 4-6 key terms, 4 quiz questions, 5 flashcards.')
PLAN = ('Course: "{t}". Plan a long, thorough lesson {i} of {k}: "{l}". It must cover: {f}\nOther lessons: {o}\n'
        'Reply as JSON: {{"summary": "2 sentences", "sections": [{{"heading": str, "points": "what this section teaches"}}]}} '
        'with 6 to 8 sections. If the subject involves calculation, end with a "Practice problems" section.')
SECTION = ('Course: "{t}", lesson "{l}". Lesson plan: {plan}\n{m}Write ONLY the body of the section "{h}" ({pts}).\n'
           'Format rules: plain Markdown. No headings, no horizontal lines, do not repeat the section title. '
           'No tables unless it is a small table of values (at most 5 rows). Short paragraphs, **bold** for key terms, '
           '"- " for bullet lists. Put every important equation on its own line between $$ and $$; keep formulas inside '
           'sentences between single $ signs. Never use \\[ \\] or \\( \\).\n'
           'For worked examples number the steps (1., 2., 3.), say in words what you do in each step, and show one '
           'displayed equation per step. For a "Practice problems" section give 4 problems, each followed by a full '
           'worked solution. Length: 350 to 500 words.')
EXTRAS = ('Lesson "{l}" of course "{t}". Sections:\n{d}\n{m}Reply as JSON: {{' + SHAPE + '}} with 6-8 key terms, '
          '6 quiz questions based on the sections, 8 flashcards.')

DIAGRAMS = """Lesson "@L@" of course "@T@". Numbered sections (starting at 0):
@D@
Create the simple teaching diagrams this lesson needs: as many as genuinely help (usually 2 to 5, at most 5) and none that are filler. Pick the best type for each:
- steps (an ordered process): {"type":"steps","title":str,"steps":[{"label":"a short meaningful name such as Plant legumes, never just Step 1","text":"one short sentence"}] (3 to 6),"loop":true if the process repeats}
- compare (two things side by side): {"type":"compare","title":str,"left":{"name":str,"points":[str]},"right":{"name":str,"points":[str]}} (2 to 5 points each)
- facts (key numbers): {"type":"facts","title":str,"items":[{"value":str,"label":str}]} (3 to 4 items)
- parts (parts of one thing and what each does): {"type":"parts","title":str,"items":[{"name":str,"role":str}]} (4 to 6 items)
- graph (maths only, a function of x): {"type":"graph","title":str,"fn":"plain-text expression such as (x^2-4)/(x-2)","xmin":number,"xmax":number,"points":[{"x":number,"y":number,"label":"1 or 2 words","open":true or false}] (0 to 2 points),"caption":str}
- conic (a circle, ellipse, parabola or hyperbola with fixed numbers; the computer draws it EXACTLY with its key points, so always use this for these curves and never "graph"): {"type":"conic","title":str,"shape":"circle" or "ellipse" or "parabola" or "hyperbola","h":number (x of the centre, or of the vertex for a parabola),"k":number (y of the centre or vertex),"r":number (circle radius),"a":number (ellipse: semi-major axis, hyperbola: semi-transverse axis),"b":number (ellipse: semi-minor axis, hyperbola: semi-conjugate axis),"p":number (parabola: distance from vertex to focus, positive),"orientation":"horizontal" or "vertical" (direction of the major or transverse axis); for a parabola "right","left","up" or "down" (the way it opens),"show":[any of "foci","vertices","covertices","asymptotes","directrix","latus","center","radius","focus","vertex"],"point":{"x":number,"y":number,"label":"P"} (optional; it must lie on the curve),"tangent":true to draw the tangent and normal at that point,"caption":str}
- parametric (a curve given by x and y in terms of t; drawn exactly with arrows for the direction): {"type":"parametric","title":str,"x":"expression in t such as 2*t+1","y":"expression in t such as t^2","tmin":number,"tmax":number,"marks":[0 to 4 values of t to mark on the curve],"caption":str}
For conic and parametric diagrams use the exact numbers of the worked examples in the lesson (one diagram per important example), and give each a short caption.
Every diagram also has "after": the number of the section it belongs after. Use only facts that appear in the lesson, keep every text short, and write maths as plain text (x^2, sqrt(x)) with no backslashes.
Reply as JSON: {"diagrams": [ ... ]}"""
IMG_PLAN = """Lesson "@L@" of course "@T@". Numbered sections (starting at 0):
@D@
@K@
Suggest the pictures that would genuinely help students understand this lesson, and rate each one. Pictures are for things that are visual by nature: anatomy and body systems, structures, real objects and equipment, machines, apparatus, maps, life cycles, plants and animals, soil layers, circuits, processes that are easier to see than to read. Never request a picture for definitions, abstract ideas, code, calculations, graphs of functions, conic sections, parametric curves, geometric figures on coordinate axes or lists, because the site draws its own simple diagrams (step lists, comparisons, fact boxes, parts lists, graphs). Give at most 3 pictures, and return an empty list if none would really help. Only the best pictures of the whole course will be used, so be honest with the priority.
Reply as JSON: {"images": [{"priority": 1 to 10 (10 = students could hardly understand the topic without it, 7 = clearly helpful, 4 = nice to have), "picture_title": "short title shown on the picture, 2 to 6 words", "caption": "one sentence saying what the picture shows (students will read it)", "kind": "labelled diagram, photo, map, life cycle or illustration", "after": number of the section it belongs after, "subject": "precisely what is shown, 1 to 3 sentences", "layout": "how it is arranged, for example: the whole heart in the centre with labels on both sides and a line pointing to each part", "labels": ["short exact label texts, at most 8, each 1 to 3 plain words; empty for a photo"]}]}"""
IMG_DIR = "courses/images"
IMAGES_PER_COURSE = int(os.environ.get("IMAGES_PER_COURSE", "12"))  # most pictures asked for per course
EXTS = ("png", "jpg", "jpeg", "webp", "svg")
SAFE_IDS = {"x", "sin", "cos", "tan", "sqrt", "abs", "ln", "log", "exp", "pi", "e"}


def example_rule(exs, start):
    """Extra instruction that puts worked examples inside a section (empty when the lesson has no calculations)."""
    if not exs:
        return ""
    return ("This lesson involves calculation, so teach it like a lecture note: explain an idea, then solve a worked example "
            "that uses it straight away, then move on to the next idea. Put these worked examples inside this section, where they "
            "fit best: " + "; ".join(str(e) for e in exs) + ". Write each example as a bold line **Example N (Level): short title** "
            f"(N counts on from {start}), then the question in one or two sentences, then numbered steps (1., 2., 3.) where each "
            "step says in words what we do and shows one displayed equation between $$ and $$, and end with a line "
            "**Answer:** followed by the final answer with units or a clear conclusion. Never skip a step. ")


def fill(tpl, **kw):
    for k, v in kw.items():
        tpl = tpl.replace("@" + k + "@", str(v))
    return tpl


PLAN2 = """Course: "@T@". Plan lesson @I@ of @K@: "@L@". It must cover: @F@
Other lessons: @O@
You are planning a complete textbook lesson that carries every student along without skipping steps.
Reply as JSON: {"summary": "2 sentences", "objectives": ["3 to 5 things the student can do by the end, each starting with a verb"], "prerequisites": "1 to 2 sentences on what the student should already know, or say that nothing is needed", "why": ["2 short paragraphs on why this matters in real life"], "calculation": true only if students must calculate or solve numerical problems in this lesson, otherwise false, "sections": [{"heading": "clear heading", "points": "what this section teaches", "examples": ["only when calculation is true: 1 to 2 worked examples that belong inside this section, each written like 'Easy: short description'; otherwise an empty list"]}]} with 5 to 7 sections in teaching order, from the simplest idea to the hardest. When calculation is true the lesson is taught like a lecture note: each section explains an idea and then solves examples that use it, so spread 7 to 10 clearly different examples (different problem types or real scenarios) over the sections, in order from Easy to Hard; a purely introductory first section may have none. When calculation is false every examples list is empty."""
SECTION2 = """Course: "@T@", lesson "@L@". Lesson plan: @P@
@M@Write ONLY the body of the section "@H@" (@X@).
Teach like a patient teacher: start with the idea in plain words, say why it is true or useful, give an everyday comparison, explain every new word the first time it appears, and build up in small steps without skipping any step. Use Markdown with no heading line and no horizontal lines. Put key points in callout lines that start with "> " followed by one of these bold labels exactly: **Definition:**, **Note:**, **In daily life:**, **Common mistake:**, **Remember:**. Use 2 to 4 callouts. Put important equations on their own line between $$ and $$ and keep formulas inside sentences between single $ signs. Never use \\[ \\] or \\( \\). @E@Length: @W@."""
WORKED = """Course: "@T@", lesson "@L@". Lesson plan: @P@
@M@Write one worked example for each of these problem types, in this order:
@X@
Every example must be a different type of problem or scenario. Use exactly this line format and nothing else:
EXAMPLE | Level | short title
GIVEN: the situation and what to find
STEP | short label | what we do in this step and why
(3 to 6 STEP lines; one small idea per step; never skip a step)
ANSWER: the final answer with units, or a clear conclusion"""
CLASSIFY = """Course: "@T@", lesson "@L@". Sections:
@D@
Decide whether students must calculate or solve numerical problems in this lesson. Reply as JSON: {"calculation": true or false, "example_plan": ["only when calculation is true: 7 to 10 clearly different problem types or real scenarios, in order from Easy to Hard, each written like 'Easy: short description'; otherwise an empty list"]}"""
PRACTICE = """Course: "@T@", lesson "@L@". Lesson plan: @P@
@M@If the lesson has no calculations, write short-answer questions that ask the student to explain, compare or apply the idea. Write 6 practice questions with full worked answers: 2 Easy, 2 Medium, 2 Hard. Use exactly this line format and nothing else:
PRACTICE | Easy
Q: the question
A: the full worked answer, step by step
(repeat; start each new level with a PRACTICE | Level line)"""
EXTRAS2 = ('Lesson "@L@" of course "@T@". Sections:\n@D@\n@M@Reply as JSON: {"recap": "3 to 4 sentences summing up the lesson", '
           + SHAPE.replace("{{", "{").replace("}}", "}") + '} with 6-8 key terms, 6 quiz questions based on the sections, 8 flashcards.')
def section_prompt(t, l, outline, h, x, mt, exs=None, start=1):
    return fill(SECTION2, T=t, L=l, P=outline, H=h, X=x, M=mt, E=example_rule(exs, start),
                W="650 to 950 words, including the worked examples" if exs else "450 to 650 words")


STOP = {"introduction", "intro", "to", "of", "and", "the", "i", "ii", "iii", "iv", "for", "in", "basic", "basics", "fundamentals"}


class DailyLimit(Exception):
    pass


class Stop(Exception):
    pass


used = 0
REPORT = []
STATS = {"covers": 0, "pictures": 0, "label_retries": 0, "label_gave_up": 0, "glitches": 0, "lessons_done": 0, "lessons_skipped": 0, "stop": ""}


def note(msg):
    print(msg)
    REPORT.append(msg)


def glitchy(t):
    """A short chunk repeated over and over (a model glitch such as a long run of \\; spacing commands)."""
    return bool(re.search(r"(.{2,12}?)\1{20,}", t or "", re.S))


def delete_course(cid):
    if os.path.isdir(f"courses/html/{cid}"):
        shutil.rmtree(f"courses/html/{cid}")
        note(f"Deleted course {cid} and its lessons")
    for f in (os.listdir(IMG_DIR) if os.path.isdir(IMG_DIR) else []):
        if re.match(re.escape(cid) + r"-l\d\d-", f) or f.startswith(f"cover-{cid}."):
            os.remove(f"{IMG_DIR}/{f}")
            note("Deleted picture " + f)


def clear_ai(cid, course):
    """Deletes pictures and covers the AI drew earlier so they go back on your list to be replaced by your own."""
    if course.get("cover"):
        for e in EXTS:
            f = f"{IMG_DIR}/cover-{cid}.{e}"
            if os.path.exists(f):
                os.remove(f)
        course.pop("cover", None)
        save(f"courses/html/{cid}/course.json", course)
        note("Removed the AI cover of " + cid)
    for les in course["lessons"]:
        lp = f"courses/html/{cid}/{les['file']}" if les["file"] else ""
        d = load(lp, None) if lp else None
        changed = False
        for g in (d or {}).get("diagrams", []):
            if g.get("type") == "image" and g.get("ai"):
                for e in EXTS:
                    f = f"{IMG_DIR}/{g['file']}.{e}"
                    if os.path.exists(f):
                        os.remove(f)
                g.pop("ai", None)
                changed = True
                note("Removed AI picture " + g["file"])
        if changed:
            save(lp, d)


def repair_lessons(title, cid, course, flags):
    """Rewrites only the sections that contain a repeated-symbol glitch."""
    mt = MATH_TEXT if flags & {"maths", "math"} else ""
    for les in course["lessons"]:
        lp = f"courses/html/{cid}/{les['file']}" if les["file"] else ""
        d = load(lp, None) if lp else None
        for sec in (d or {}).get("sections", []):
            if glitchy(sec.get("body", "")):
                if used > BUDGET or time.time() - START > MAX_MIN * 60:
                    return
                outline = "; ".join(x["heading"] for x in d["sections"])
                exs = ["one or two worked examples that apply the idea of this section"] if d.get("examples_version") == 3 and "Example" in sec.get("body", "") else None
                new = ask(section_prompt(title, d["title"], outline, sec["heading"], "", mt, exs), as_json=False, max_tokens=4000 if exs else 2800)
                if new and not glitchy(new):
                    sec["body"] = new
                    save(lp, d)
                    note(f"Repaired a broken section in {lp}")
START = time.time()
models_seen = set()


def _nap(seconds):
    """Sleep, but never past this run's time limit: stop early and keep what is finished."""
    if time.time() - START + seconds > MAX_MIN * 60:
        raise Stop("Time is up for this run - finished work is saved and the next run continues")
    time.sleep(seconds)

def ask(prompt, as_json=True, max_tokens=4500, tries=4):
    global used
    attempts = 0
    slow = 0  # slow replies are counted separately, so a short slow patch does not end the call
    user = prompt + ("\nReply with valid JSON only." if as_json else "")
    while attempts < tries and slow < 6:
        if time.time() - START > MAX_MIN * 60:
            raise Stop("Time is up for this run - finished work is saved and the next run continues")
        now = time.time()
        free = [s for s in SLOTS if s not in dead and COOL.get(s, 0) <= now]
        if not free:
            resting = [COOL[s] for s in SLOTS if s not in dead and s in COOL]
            if not resting:
                raise DailyLimit("Every key and model has reached its limit")
            pause = max(1, min(min(resting) - now, 300))
            print("Every option is resting after a slow reply - waiting", int(pause), "seconds")
            _nap(pause)
            continue
        slot = free[0]
        provider, model, key = slot
        payload = {"model": model, "temperature": 0.4,
                   "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]}
        if provider == "groq":
            payload["max_completion_tokens"] = max_tokens
            if model.startswith("openai/gpt-oss"):
                payload["reasoning_effort"] = "low"
        else:
            payload["max_tokens"] = max_tokens
        if as_json:
            payload["response_format"] = {"type": "json_object"}
        req = urllib.request.Request(URLS[provider], json.dumps(payload).encode(),
                                     {"Authorization": "Bearer " + key, "Content-Type": "application/json",
                                      "User-Agent": "school-course-generator/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                data = json.load(r)
            tokens = data.get("usage", {}).get("total_tokens", 3000)
            used += tokens
            models_seen.add(model)
            _nap(tokens * 60 / TPM)  # stay under the per-minute token limit
            text = (data["choices"][0]["message"]["content"] or "").strip()
            if not text:
                attempts += 1
                continue
            return json.loads(text) if as_json else text
        except urllib.error.HTTPError as e:
            body = e.read()[:400]
            low = body.lower()
            if e.code == 429:
                wait = float(e.headers.get("retry-after") or 30)
                if wait > 180 or b"per day" in low or b"tpd" in low or b"rpd" in low:
                    print("Daily limit reached for", model, "- switching to the next key or model")
                    dead.add(slot)
                else:
                    _nap(wait + 1)
                    attempts += 1
            elif e.code in (401, 403):
                print("A key was rejected - skipping it")
                dead.update(s for s in SLOTS if s[2] == key)
            elif e.code == 404 or b"model_not_found" in low or b"decommissioned" in low:
                print("Model not available:", model)
                dead.update(s for s in SLOTS if s[1] == model)
            elif e.code >= 500:
                _nap(10)
                attempts += 1
            else:
                print("HTTP", e.code, body)  # e.g. invalid JSON from the model: retry, then skip
                _nap(3)
                attempts += 1
        except (TimeoutError, urllib.error.URLError):
            # a slow or unreachable service: rest this model/key for 3 minutes and use the next one
            print("No answer from", model, "in time - resting it for 3 minutes and trying the next one")
            COOL[slot] = time.time() + 180
            slow += 1
        except (json.JSONDecodeError, KeyError, TypeError, OSError):
            # an unreadable reply: retry
            print("Unreadable reply, retrying")
            _nap(5)
            attempts += 1
    return None


def corrupt(d):
    """LaTeX like \\frac or \\times written with single backslashes turns into control characters in JSON."""
    s = json.dumps(d, ensure_ascii=False)
    return bool(re.search(r"(?<!\\)(?:\\\\)*\\(?:[fbrt]|n(?:eq\b|abla))", s))


def good(d, maths):
    try:
        ok = (len(d["quiz"]) >= 3 and len(d["flashcards"]) >= 3 and len(d["key_terms"]) >= 3
              and all(len(q["options"]) == 4 and q["answer"] in range(4) for q in d["quiz"]))
    except (KeyError, TypeError):
        return False
    return ok and not (maths and corrupt(d))


def parse_examples(t):
    out, cur = [], None
    for line in t.splitlines():
        x, u = line.strip(), line.strip().upper()
        if u.startswith("EXAMPLE"):
            p = [y.strip() for y in x.split("|")] + ["", ""]
            cur = {"level": p[1], "title": p[2] or "Example", "given": "", "steps": [], "answer": ""}
            out.append(cur)
        elif cur is None or not x:
            continue
        elif u.startswith("GIVEN:"):
            cur["given"] = x[6:].strip()
        elif u.startswith("STEP"):
            p = [y.strip() for y in x.split("|", 2)]
            if len(p) == 3:
                cur["steps"].append({"label": p[1], "text": p[2]})
        elif u.startswith("ANSWER:"):
            cur["answer"] = x[7:].strip()
        elif cur["answer"]:
            cur["answer"] += " " + x
        elif cur["steps"]:
            cur["steps"][-1]["text"] += " " + x
        else:
            cur["given"] += " " + x
    return [e for e in out if e["given"] and len(e["steps"]) >= 2 and e["answer"]]


def parse_practice(t):
    out, cur, lvl, mode = [], None, "", "q"
    for line in t.splitlines():
        x, u = line.strip(), line.strip().upper()
        if u.startswith("PRACTICE"):
            lvl = (x.split("|") + ["", ""])[1].strip()
        elif u.startswith("Q:"):
            cur, mode = {"level": lvl, "q": x[2:].strip(), "a": ""}, "q"
            out.append(cur)
        elif u.startswith("A:") and cur:
            cur["a"], mode = x[2:].strip(), "a"
        elif x and cur:
            cur[mode] += ("\n" if mode == "a" else " ") + x
    return [p for p in out if p["q"] and p["a"]]


def gen_examples(t, ltitle, outline, types, mt, dr, dpath=None):
    """Worked examples in batches of 4, one per problem type, saving progress. False if a batch failed."""
    batches = [types[i:i + 4] for i in range(0, len(types), 4)]
    for bi in range(dr.get("ex_batches", 0), len(batches)):
        x = "\n".join(f"{n}. {v}" for n, v in enumerate(batches[bi], 1))
        txt = ask(fill(WORKED, T=t, L=ltitle, P=outline, X=x, M=mt or MATH_TEXT), as_json=False, max_tokens=3500)
        items = parse_examples(txt) if txt and not glitchy(txt) else []
        if not items:
            if dpath:
                save(dpath, dr)
            return False
        dr["examples"] = dr.get("examples", []) + items
        dr["ex_batches"] = bi + 1
        if dpath:
            save(dpath, dr)
    return True


def fix_examples(title, cid, course, flags):
    """Lessons already in the textbook style: no worked examples unless the lesson has calculations, then 7 to 10."""
    for les in course["lessons"]:
        lp = f"courses/html/{cid}/{les['file']}" if les["file"] else ""
        d = load(lp, None) if lp else None
        if not d or "objectives" not in d or d.get("examples_version") in (2, 3):
            continue
        if used > BUDGET or time.time() - START > MAX_MIN * 60:
            return
        digest = "\n".join(f"## {x['heading']}\n{x['body'][:500]}" for x in d["sections"])
        r = ask(fill(CLASSIFY, T=title, L=d["title"], D=digest), max_tokens=1200)
        if not isinstance(r, dict):
            continue
        plan = r.get("example_plan")
        if r.get("calculation") and isinstance(plan, list) and len(plan) >= 5:
            dr = {"examples": [], "ex_batches": 0}
            if not gen_examples(title, d["title"], "; ".join(x["heading"] for x in d["sections"]), plan[:10], "", dr):
                continue
            d["examples"] = dr["examples"]
        else:
            d["examples"] = []
        d["examples_version"] = 2
        save(lp, d)
        note(f"Worked examples fixed in {lp}: {len(d['examples'])}")


def clear_covers(cid, course):
    for e in EXTS:
        f = f"{IMG_DIR}/cover-{cid}.{e}"
        if os.path.exists(f):
            os.remove(f)
            note("Removed cover " + f)
    if course.pop("cover", None):
        save(f"courses/html/{cid}/course.json", course)


def replan_images(cid, course):
    """Throws away the pending picture requests of a course and plans them again (uploaded pictures stay)."""
    for les in course["lessons"]:
        lp = f"courses/html/{cid}/{les['file']}" if les["file"] else ""
        d = load(lp, None) if lp else None
        if d and d.pop("images_version", None) is not None:
            save(lp, d)


def write_lesson(t, i, k, les, titles, flags, dpath):
    maths = bool(flags & {"maths", "math"})
    c = dict(T=t, I=i, K=k, L=les["title"], O="; ".join(titles), F=les.get("focus") or "the usual content of this topic")
    if "short" in flags:
        for _ in range(2):
            d = ask(LESSON.format(t=t, i=i, k=k, l=les["title"], o=c["O"], f=c["F"], m=MATH_JSON if maths else ""))
            if d and len(d.get("sections", [])) >= 2 and good(d, maths):
                return d
        return None
    mt = MATH_TEXT if maths else ""
    dr = load(dpath, {})  # progress is saved after every step, so a stop never wastes work
    plan = dr.get("plan") or ask(fill(PLAN2, **c), max_tokens=3000)
    if not isinstance(plan, dict) or len(plan.get("sections", [])) < 4 or not plan.get("objectives"):
        return None
    dr["plan"] = plan
    secs = dr.setdefault("secs", [])
    outline = "; ".join(x["heading"] for x in plan["sections"])
    calc = bool(plan.get("calculation"))
    ex_lists = []  # worked examples planned for each section (empty lists when the lesson has no calculations)
    for n, x in enumerate(plan["sections"]):
        e = x.get("examples")
        e = [str(v) for v in e if v] if isinstance(e, list) and calc else []
        if calc and not e and n > 0:
            e = ["one worked example that applies the idea of this section"]
        ex_lists.append(e[:2])
    for n in range(len(secs), len(plan["sections"])):
        x, exs = plan["sections"][n], ex_lists[n]
        start = 1 + sum(len(v) for v in ex_lists[:n])
        body = ask(section_prompt(t, les["title"], outline, x["heading"], x.get("points", ""), mt, exs, start),
                   as_json=False, max_tokens=4000 if exs else 2800)
        if body and glitchy(body):
            STATS["glitches"] += 1
            note(f"Glitch in a section of lesson {i}: writing it again")
            body = ask(section_prompt(t, les["title"], outline, x["heading"], x.get("points", ""), mt, exs, start),
                       as_json=False, max_tokens=4000 if exs else 2800)
        if not body or glitchy(body):
            save(dpath, dr)
            return None
        secs.append({"heading": x["heading"], "body": body, "code": ""})
        save(dpath, dr)
    if "practice" not in dr:
        txt = ask(fill(PRACTICE, T=t, L=les["title"], P=outline, M=mt), as_json=False, max_tokens=3000)
        items = parse_practice(txt) if txt and not glitchy(txt) else []
        if not items:
            save(dpath, dr)
            return None
        dr["practice"] = items
        save(dpath, dr)
    digest = "\n".join(f"## {x['heading']}\n{x['body'][:900]}" for x in secs)
    ex = ask(fill(EXTRAS2, T=t, L=les["title"], D=digest, M=MATH_JSON if maths else ""))
    if not ex or not good(ex, maths) or not ex.get("recap"):
        return None
    why = plan.get("why")
    return {"title": les["title"], "summary": plan.get("summary", ""), "objectives": [str(o) for o in plan["objectives"]],
            "prerequisites": str(plan.get("prerequisites", "")), "why": why if isinstance(why, list) else [str(why or "")],
            "sections": secs, "examples": [], "examples_version": 3, "practice": dr["practice"], "recap": ex["recap"],
            "key_terms": ex["key_terms"], "quiz": ex["quiz"], "flashcards": ex["flashcards"]}


def make_code(title, used):
    raw = re.findall(r"[A-Za-z0-9]+", title)
    last = raw[-1].lower() if len(raw) > 1 else ""
    num = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5}.get(last) or (int(last) if last.isdigit() else None)
    ws = [w for w in re.findall(r"[A-Za-z]+", title) if w.lower() not in STOP] or re.findall(r"[A-Za-z]+", title) or ["X"]
    base = ws[0][:3].upper().ljust(3, "X")
    cands = ([base + str(num)] if num else []) + [base]
    if len(ws) > 1:
        cands.append("".join(w[0] for w in ws)[:3].upper().ljust(3, "X"))
    for c in cands:
        if c not in used:
            return c
    n = 2
    while base + str(n) in used:
        n += 1
    return base + str(n)


def theme_for(title, flags, taken):
    """A colour (hue) and a 3-letter code that no other course uses. Override the colour with [color=210]."""
    hues, n = [t["hue"] for t in taken], len(taken)
    forced = next((int(f[6:]) for f in flags if re.fullmatch(r"color=\d+", f)), None)
    gap = 20 if n < 15 else 10 if n < 30 else 4
    hue = forced % 360 if forced is not None else round(n * 137.508 + 20) % 360
    k = 0
    while forced is None and k < 400 and any(min(abs(hue - x), 360 - abs(hue - x)) < gap for x in hues):
        k += 1
        hue = round((n + k) * 137.508 + 20) % 360
    return {"hue": hue, "code": make_code(title, [t["code"] for t in taken])}


def ok_expr(e):
    e = str(e).lower()
    return bool(re.fullmatch(r"[0-9a-z+\-*/^().,\s]+", e)) and all(i in SAFE_IDS for i in re.findall(r"[a-z]+", e))


def check(g):
    try:
        t = g.get("type")
        if t == "steps":
            return 3 <= len(g["steps"]) <= 8 and all(x.get("label") for x in g["steps"])
        if t == "compare":
            return all(g[k].get("name") and len(g[k]["points"]) >= 2 for k in ("left", "right"))
        if t == "facts":
            return len(g["items"]) >= 2 and all(x.get("value") and x.get("label") for x in g["items"])
        if t == "parts":
            return len(g["items"]) >= 3 and all(x.get("name") for x in g["items"])
        if t == "graph":
            return ok_expr(g["fn"]) and float(g["xmin"]) < float(g["xmax"])
        if t in ("conic", "parametric"):
            return bool(conic_svg(g) if t == "conic" else param_svg(g))
    except (KeyError, TypeError, AttributeError, ValueError, ZeroDivisionError, OverflowError, SyntaxError, NameError):
        return False
    return False


def make_diagrams(t, d):
    """Returns a list of valid diagrams (maybe empty), or None if the model call failed."""
    digest = "\n".join(f"{i}. {s['heading']}: {s['body'][:700]}" for i, s in enumerate(d["sections"]))
    out = ask(DIAGRAMS.replace("@T@", t).replace("@L@", d["title"]).replace("@D@", digest), max_tokens=3000)
    if not isinstance(out, dict):
        return None
    return [g for g in (out.get("diagrams") or []) if isinstance(g, dict) and check(g)][:5]


# ---------- exact figures drawn by this script: conic sections and parametric curves ----------
# The AI only supplies numbers (centre, a, b, p ...). Everything else is computed here, so the drawing is exact.
FIG_W, FIG_H, FIG_FOOT = 640, 440, 56
INK, GREY, BLUE, RED, GREEN = "#1f2937", "#9ca3af", "#1d4ed8", "#c2410c", "#15803d"
FONT = "Arial, Helvetica, sans-serif"
FN = {"sin": math.sin, "cos": math.cos, "tan": math.tan, "sqrt": math.sqrt, "abs": abs, "ln": math.log,
      "log": math.log10, "exp": math.exp, "pi": math.pi, "e": math.e}


def fnum(v, lo=-1e5, hi=1e5):
    x = float(v)
    if x != x or not lo <= x <= hi:
        raise ValueError("number out of range")
    return x


def pretty(v):
    v = round(float(v), 2)
    t = str(int(v)) if v == int(v) else f"{v:g}"
    return t.replace("-", "\u2212")


def pt_label(name, x, y):
    return f"{name} ({pretty(x)}, {pretty(y)})"


def sq(v):  # (v)^2 helper for equation text
    return pretty(v) + "\u00b2"


MINUS = "\u2212"


def shifted(var, c):  # x, 3 -> (x \u2212 3) ; x, 0 -> x
    c = round(c, 2)
    if c == 0:
        return var
    return "(" + var + (" " + MINUS if c > 0 else " +") + " " + pretty(abs(c)) + ")"


def ratio_text(r):
    f = Fraction(r).limit_denominator(12)
    return f"{f.numerator}/{f.denominator}" if abs(float(f) - r) < 1e-6 and f.denominator > 1 else pretty(r)


class Fig:
    def __init__(self, xmin, xmax, ymin, ymax, title=""):
        self.ph = FIG_H - FIG_FOOT
        m = 14
        self.s = min((FIG_W - 2 * m) / (xmax - xmin), (self.ph - 2 * m) / (ymax - ymin))
        self.ox = FIG_W / 2 - (xmin + xmax) / 2 * self.s
        self.oy = self.ph / 2 + (ymin + ymax) / 2 * self.s
        self.back, self.front, self.boxes, self.title, self.obst = [], [], [], title, []

    def X(self, x): return self.ox + x * self.s
    def Y(self, y): return self.oy - y * self.s

    def win(self):  # visible world window (xlo, xhi, ylo, yhi)
        return ((4 - self.ox) / self.s, (FIG_W - 4 - self.ox) / self.s, (self.oy - (self.ph - 4)) / self.s, (self.oy - 4) / self.s)

    def line(self, x1, y1, x2, y2, color=INK, w=1.5, dash="", arrow=False, back=True):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        a = ' marker-end="url(#ah)"' if arrow else ""
        ax, ay, bx, by = self.X(x1), self.Y(y1), self.X(x2), self.Y(y2)
        n = min(150, int(math.hypot(bx - ax, by - ay) / 6) + 1)
        self.obst += [(ax + (bx - ax) * i / n, ay + (by - ay) * i / n) for i in range(n + 1)]
        (self.back if back else self.front).append(
            f'<line x1="{self.X(x1):.1f}" y1="{self.Y(y1):.1f}" x2="{self.X(x2):.1f}" y2="{self.Y(y2):.1f}" '
            f'stroke="{color}" stroke-width="{w}"{d}{a}/>')

    def dim(self, x1, y1, x2, y2, off, text, color):
        """A double-headed measuring arrow between two points, pushed sideways by off=(px, py) pixels, with its value on it."""
        ax, ay, bx, by = self.X(x1) + off[0], self.Y(y1) + off[1], self.X(x2) + off[0], self.Y(y2) + off[1]
        self.obst += [(ax + (bx - ax) * i / 20, ay + (by - ay) * i / 20) for i in range(21)]
        for (px_, py_, qx_, qy_) in ((self.X(x1), self.Y(y1), ax, ay), (self.X(x2), self.Y(y2), bx, by)):
            if abs(off[0]) + abs(off[1]) > 3:
                self.front.append(f'<line x1="{px_:.1f}" y1="{py_:.1f}" x2="{qx_:.1f}" y2="{qy_:.1f}" stroke="{color}" stroke-width="1" stroke-dasharray="2 3"/>')
        self.front.append(f'<line x1="{ax:.1f}" y1="{ay:.1f}" x2="{bx:.1f}" y2="{by:.1f}" stroke="{color}" stroke-width="1.6" '
                          f'marker-start="url(#ah2)" marker-end="url(#ah2)"/>')
        w = len(text) * 8.2
        mx, my = (ax + bx) / 2, (ay + by) / 2
        self.boxes.append((mx - w / 2, my - 10, mx + w / 2, my + 8))
        self.front.append(f'<text x="{mx:.1f}" y="{my + 5:.1f}" text-anchor="middle" font-size="14" font-weight="bold" fill="{color}" '
                          f'stroke="#fff" stroke-width="4" paint-order="stroke">{html.escape(text)}</text>')

    def ray(self, x, y, dx, dy, color, w=1.6, dash="", both=True):
        """A line through (x, y) with direction (dx, dy), cut at the edge of the picture."""
        xl, xh, yl, yh = self.win()
        ts = []
        for t in ([-1, 1] if both else [1]):
            lim = []
            if dx: lim += [(xh - x) / dx if dx * t > 0 else (xl - x) / dx]
            if dy: lim += [(yh - y) / dy if dy * t > 0 else (yl - y) / dy]
            ts.append(t * min(abs(v) for v in lim))
        t0, t1 = (min(ts), max(ts)) if both else (0, ts[0])
        self.line(x + dx * t0, y + dy * t0, x + dx * t1, y + dy * t1, color, w, dash)
        return (x + dx * t1, y + dy * t1)

    def path(self, pts, color=BLUE, w=3.4):
        seg = " ".join(f"{'M' if i == 0 else 'L'}{self.X(x):.1f},{self.Y(y):.1f}" for i, (x, y) in enumerate(pts))
        self.obst += [(self.X(x), self.Y(y)) for x, y in pts]
        self.front.append(f'<path d="{seg}" fill="none" stroke="{color}" stroke-width="{w}" stroke-linejoin="round" clip-path="url(#cp)"/>')

    def dot(self, x, y, color=INK, r=4.2, hollow=False):
        f = "#fff" if hollow else color
        cx_, cy_ = self.X(x), self.Y(y)
        self.obst += [(cx_, cy_)] + [(cx_ + 6 * math.cos(i * 0.785), cy_ + 6 * math.sin(i * 0.785)) for i in range(8)]
        self.front.append(f'<circle cx="{self.X(x):.1f}" cy="{self.Y(y):.1f}" r="{r}" fill="{f}" stroke="{color}" stroke-width="1.6"/>')

    def arrow_at(self, x, y, dx, dy, color=BLUE, size=9):
        a = math.atan2(-dy, dx)
        px, py = self.X(x), self.Y(y)
        p = [(px + size * math.cos(a), py + size * math.sin(a)),
             (px + size * 0.7 * math.cos(a + 2.5), py + size * 0.7 * math.sin(a + 2.5)),
             (px + size * 0.7 * math.cos(a - 2.5), py + size * 0.7 * math.sin(a - 2.5))]
        self.front.append('<polygon points="' + " ".join(f"{u:.1f},{v:.1f}" for u, v in p) + f'" fill="{color}"/>')

    def label(self, x, y, text, color=INK, size=14, bold=False, prefer=0, fixed=None):
        """Puts text next to a point, trying several positions so labels do not overlap."""
        w, h = len(text) * size * 0.58, size + 2
        px, py = self.X(x), self.Y(y)
        cand = [(9, -9, "start"), (9, 17, "start"), (-9, -9, "end"), (-9, 17, "end"), (0, -14, "middle"), (0, 24, "middle"),
                (9, 4, "start"), (-9, 4, "end"), (9, -26, "start"), (-9, -26, "end"), (9, 34, "start"), (-9, 34, "end"),
                (0, -34, "middle"), (0, 44, "middle")]
        cand = (cand[prefer:] + cand[:prefer]) if not fixed else [fixed]
        best, best_score, fallback = None, 1e9, None
        for dx, dy, anc in cand:
            tx, ty = px + dx, py + dy
            x0 = tx if anc == "start" else tx - w if anc == "end" else tx - w / 2
            box = (x0, ty - h + 3, x0 + w, ty + 3)
            if fallback is None:
                fallback = (tx, ty, anc, box)
            if not (box[0] >= 2 and box[2] <= FIG_W - 2 and box[1] >= 2 and box[3] <= self.ph - 2):
                continue
            clash = sum(not (box[2] < b[0] or box[0] > b[2] or box[3] < b[1] or box[1] > b[3]) for b in self.boxes)
            hits = sum(1 for (ox_, oy_) in self.obst if box[0] - 1 <= ox_ <= box[2] + 1 and box[1] - 1 <= oy_ <= box[3] + 1)
            score = clash * 60 + hits
            if score < best_score:
                best, best_score = (tx, ty, anc, box), score
            if score == 0:
                break
        if best is None:
            best = fallback
        tx, ty, anc, box = best
        self.boxes.append(box)
        wt = ' font-weight="bold"' if bold else ""
        self.front.append(f'<text x="{tx:.1f}" y="{ty:.1f}" text-anchor="{anc}" font-size="{size}" fill="{color}"{wt} '
                          f'stroke="#fff" stroke-width="3.5" paint-order="stroke">{html.escape(text)}</text>')

    def axes(self, ticks=False):
        xl, xh, yl, yh = self.win()
        if not (xl < 0 < xh and yl < 0 < yh):
            return
        self.line(xl, 0, xh, 0, "#374151", 1.3, arrow=True)
        self.line(0, yl, 0, yh, "#374151", 1.3, arrow=True)
        self.front.append(f'<text x="{FIG_W - 12}" y="{self.Y(0) + 16:.1f}" font-size="14" font-style="italic" fill="{INK}" text-anchor="end">x</text>')
        self.front.append(f'<text x="{self.X(0) + 9:.1f}" y="16" font-size="14" font-style="italic" fill="{INK}">y</text>')
        self.boxes += [(FIG_W - 24, self.Y(0), FIG_W - 2, self.Y(0) + 20), (self.X(0), 2, self.X(0) + 20, 20)]
        if ticks:
            step = nice_step(max(xh - xl, yh - yl) / 8)
            k = math.ceil(xl / step)
            while k * step < xh - step * 0.3:
                v = k * step
                if abs(v) > 1e-9:
                    self.back.append(f'<line x1="{self.X(v):.1f}" y1="{self.Y(0) - 4:.1f}" x2="{self.X(v):.1f}" y2="{self.Y(0) + 4:.1f}" stroke="#374151"/>')
                    self.front.append(f'<text x="{self.X(v):.1f}" y="{self.Y(0) + 17:.1f}" font-size="11" text-anchor="middle" fill="#4b5563">{pretty(v)}</text>')
                    self.boxes.append((self.X(v) - 10, self.Y(0) + 6, self.X(v) + 10, self.Y(0) + 20))
                k += 1
            k = math.ceil(yl / step)
            while k * step < yh - step * 0.3:
                v = k * step
                if abs(v) > 1e-9:
                    self.back.append(f'<line x1="{self.X(0) - 4:.1f}" y1="{self.Y(v):.1f}" x2="{self.X(0) + 4:.1f}" y2="{self.Y(v):.1f}" stroke="#374151"/>')
                    self.front.append(f'<text x="{self.X(0) - 8:.1f}" y="{self.Y(v) + 4:.1f}" font-size="11" text-anchor="end" fill="#4b5563">{pretty(v)}</text>')
                    self.boxes.append((self.X(0) - 36, self.Y(v) - 7, self.X(0) - 6, self.Y(v) + 7))
                k += 1

    def svg(self, line1, line2=""):
        foot = (f'<rect x="10" y="{self.ph + 4}" width="{FIG_W - 20}" height="{FIG_FOOT - 8}" rx="8" fill="#f1f5f9" stroke="#94a3b8" stroke-width="1.2"/>'
                f'<text x="{FIG_W / 2}" y="{self.ph + 25}" text-anchor="middle" font-size="17" font-weight="bold" fill="{INK}">{html.escape(line1)}</text>')
        line2 = line2.replace("   ", "  \u00b7  ")
        if line2:
            foot += f'<text x="{FIG_W / 2}" y="{self.ph + 44}" text-anchor="middle" font-size="13" fill="#334155">{html.escape(line2)}</text>'
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {FIG_W} {FIG_H}" font-family="{FONT}" role="img" '
                f'aria-label="{html.escape(self.title)}"><title>{html.escape(self.title)}</title>'
                f'<defs><marker id="ah" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto">'
                f'<path d="M0,0 L10,5 L0,10 z" fill="#374151"/></marker>'
                f'<marker id="ah2" viewBox="0 0 10 10" refX="5" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
                f'<path d="M0,0 L10,5 L0,10 z" fill="#374151"/></marker>'
                f'<clipPath id="cp"><rect x="2" y="2" width="{FIG_W - 4}" height="{self.ph - 4}"/></clipPath></defs>'
                f'<rect width="{FIG_W}" height="{FIG_H}" fill="#ffffff"/>'
                f'<g clip-path="url(#cp)">{"".join(self.back)}</g>{"".join(self.front)}{foot}</svg>')


def nice_step(raw):
    p = 10 ** math.floor(math.log10(max(raw, 1e-9)))
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * p:
            return m * p
    return 10 * p


def conic_svg(g):
    """Exact SVG of a circle, ellipse, parabola or hyperbola from its numbers. Raises ValueError if the numbers make no sense."""
    shape = str(g.get("shape", "")).lower()
    h, k = fnum(g.get("h", 0)), fnum(g.get("k", 0))
    show = {str(v).lower() for v in (g.get("show") or [])}
    hor = str(g.get("orientation", "horizontal")).lower() not in ("vertical", "up", "down")
    title = str(g.get("title") or shape.title())
    pt = g.get("point") if isinstance(g.get("point"), dict) else None
    if shape == "circle":
        r = fnum(g.get("r", g.get("a")), 1e-6)
        ext = (r, r)
        F = lambda x, y: ((x - h) ** 2 + (y - k) ** 2 - r * r, 2 * (x - h), 2 * (y - k))
        show = show or {"center", "radius"}
        eq = f"{shifted('x', h)}\u00b2 + {shifted('y', k)}\u00b2 = {sq(r)}"
        info = f"centre ({pretty(h)}, {pretty(k)})   radius r = {pretty(r)}"
    elif shape == "ellipse":
        a, b = fnum(g.get("a"), 1e-6), fnum(g.get("b"), 1e-6)
        if b > a:
            a, b = b, a
        if a - b < 1e-9:
            raise ValueError("ellipse is a circle")
        c = math.sqrt(a * a - b * b)
        ext = (a, b) if hor else (b, a)
        if hor:
            F = lambda x, y: ((x - h) ** 2 / a ** 2 + (y - k) ** 2 / b ** 2 - 1, 2 * (x - h) / a ** 2, 2 * (y - k) / b ** 2)
        else:
            F = lambda x, y: ((x - h) ** 2 / b ** 2 + (y - k) ** 2 / a ** 2 - 1, 2 * (x - h) / b ** 2, 2 * (y - k) / a ** 2)
        show = show or {"foci", "vertices", "covertices"}
        dx2, dy2 = (a * a, b * b) if hor else (b * b, a * a)
        eq = f"{shifted('x', h)}\u00b2/{pretty(dx2)} + {shifted('y', k)}\u00b2/{pretty(dy2)} = 1"
        info = f"a = {pretty(a)}   b = {pretty(b)}   c = \u221a{pretty(a * a - b * b)} \u2248 {pretty(c)}   e = c/a \u2248 {pretty(c / a)}"
    elif shape == "hyperbola":
        a, b = fnum(g.get("a"), 1e-6), fnum(g.get("b"), 1e-6)
        c = math.sqrt(a * a + b * b)
        ext = (max(a * 2.1, c * 1.3), max(b * 2.1, 0.5 * a)) if hor else (max(b * 2.1, 0.5 * a), max(a * 2.1, c * 1.3))
        if hor:
            F = lambda x, y: ((x - h) ** 2 / a ** 2 - (y - k) ** 2 / b ** 2 - 1, 2 * (x - h) / a ** 2, -2 * (y - k) / b ** 2)
        else:
            F = lambda x, y: ((y - k) ** 2 / a ** 2 - (x - h) ** 2 / b ** 2 - 1, -2 * (x - h) / b ** 2, 2 * (y - k) / a ** 2)
        show = show or {"foci", "vertices", "asymptotes"}
        u, v = ("x", "y") if hor else ("y", "x")
        cu, cv = (h, k) if hor else (k, h)
        eq = f"{shifted(u, cu)}\u00b2/{pretty(a * a)} \u2212 {shifted(v, cv)}\u00b2/{pretty(b * b)} = 1"
        info = f"a = {pretty(a)}   b = {pretty(b)}   c = \u221a{pretty(a * a + b * b)} \u2248 {pretty(c)}   e = c/a \u2248 {pretty(c / a)}"
    elif shape == "parabola":
        p = fnum(g.get("p", g.get("a")), 1e-6)
        way = str(g.get("orientation", "right")).lower()
        if way not in ("right", "left", "up", "down"):
            way = "right"
        sgn = 1 if way in ("right", "up") else -1
        hor = way in ("right", "left")
        if hor:
            F = lambda x, y: ((y - k) ** 2 - 4 * sgn * p * (x - h), -4 * sgn * p, 2 * (y - k))
            eq = f"{shifted('y', k)}\u00b2 = {'' if sgn > 0 else MINUS}{pretty(4 * p)}{shifted('x', h)}"
        else:
            F = lambda x, y: ((x - h) ** 2 - 4 * sgn * p * (y - k), 2 * (x - h), -4 * sgn * p)
            eq = f"{shifted('x', h)}\u00b2 = {'' if sgn > 0 else MINUS}{pretty(4 * p)}{shifted('y', k)}"
        ext = (3.4 * p, 3.4 * p)
        show = show or {"focus", "vertex", "directrix"}
        info = f"vertex ({pretty(h)}, {pretty(k)})   focus at distance p = {pretty(p)}   directrix {'x' if hor else 'y'} = {pretty((h if hor else k) - sgn * p)}"
    else:
        raise ValueError("unknown shape")
    # picture window: centred on the figure, equal scale in x and y
    if shape == "parabola":
        along0, along1 = (-2.3 * p, 3.4 * p)
        if hor:
            x0, x1 = (h + along0, h + along1) if sgn > 0 else (h - along1, h - along0)
            y0, y1 = k - ext[1], k + ext[1]
        else:
            y0, y1 = (k + along0, k + along1) if sgn > 0 else (k - along1, k - along0)
            x0, x1 = h - ext[0], h + ext[0]
    else:
        pad = 1.22 if shape != "hyperbola" else 1.0
        x0, x1, y0, y1 = h - ext[0] * pad, h + ext[0] * pad, k - ext[1] * pad, k + ext[1] * pad
    if shape in ("ellipse", "hyperbola") and ("directrices" in show or "directrix" in show):
        dd = a * a / c
        if dd <= 2.4 * a:
            if hor:
                x0, x1 = min(x0, h - dd * 1.1), max(x1, h + dd * 1.1)
            else:
                y0, y1 = min(y0, k - dd * 1.1), max(y1, k + dd * 1.1)
    if (x1 - x0) > 6 * (y1 - y0) or (y1 - y0) > 6 * (x1 - x0):
        raise ValueError("shape too stretched to draw")
    near = lambda lo, hi: lo - 0.35 * (hi - lo) <= 0 <= hi + 0.35 * (hi - lo)  # axes only if the origin is close by
    if near(x0, x1) and near(y0, y1):
        x0, x1, y0, y1 = min(x0, -0.06 * (x1 - x0)), max(x1, 0.06 * (x1 - x0)), min(y0, -0.06 * (y1 - y0)), max(y1, 0.06 * (y1 - y0))
    fig = Fig(x0, x1, y0, y1, title)
    fig.axes()
    xl, xh, yl, yh = fig.win()
    # --- the curve
    if shape in ("circle", "ellipse"):
        ax_, ay_ = (r, r) if shape == "circle" else ((a, b) if hor else (b, a))
        fig.path([(h + ax_ * math.cos(2 * math.pi * i / 240), k + ay_ * math.sin(2 * math.pi * i / 240)) for i in range(241)])
    elif shape == "hyperbola":
        for sd in (1, -1):
            pts = [((h + sd * a * math.cosh(t), k + b * math.sinh(t)) if hor else (h + b * math.sinh(t), k + sd * a * math.cosh(t)))
                   for t in [i / 40 - 4 for i in range(321)]]
            fig.path(pts)
    else:
        S = 8 * p
        pts = []
        for i in range(321):
            sv = (i / 160 - 1) * S
            q = sv * sv / (4 * p)
            pts.append((h + sgn * q, k + sv) if hor else (h + sv, k + sgn * q))
        fig.path(pts)
    # --- helper lines
    if shape == "hyperbola" and "asymptotes" in show:
        for sg in (1, -1):
            dx, dy = (a, sg * b) if hor else (b, sg * a)
            fig.ray(h, k, dx, dy, GREY, 1.3, "6 5")
        m_ = b / a if hor else a / b
        lx = h + 0.62 * (xh - h)
        fig.label(lx, k + m_ * (lx - h), (f"y = \u00b1{ratio_text(m_)}x" if not (h or k) else f"slope \u00b1{ratio_text(m_)}"), "#475569", 13, True, prefer=0)
    if shape == "parabola" and ("directrix" in show or "directrices" in show):
        if hor:
            fig.line(h - sgn * p, yl, h - sgn * p, yh, GREEN, 1.6, "7 5")
            fig.label(h - sgn * p, k + 2.6 * p, "directrix", GREEN, 12, prefer=0)
        else:
            fig.line(xl, k - sgn * p, xh, k - sgn * p, GREEN, 1.6, "7 5")
            fig.label(h + 2.2 * p, k - sgn * p, "directrix", GREEN, 12, prefer=4)
    if shape in ("ellipse", "hyperbola") and ("directrices" in show or "directrix" in show):
        dd = a * a / c
        for sg in (1, -1):
            if hor:
                fig.line(h + sg * dd, yl, h + sg * dd, yh, GREEN, 1.4, "7 5")
            else:
                fig.line(xl, k + sg * dd, xh, k + sg * dd, GREEN, 1.4, "7 5")
    # --- key points
    if shape == "circle":
        if "radius" in show:
            ang = math.radians(35)
            px_, py_ = h + r * math.cos(ang), k + r * math.sin(ang)
            if pt and "x" in pt and "y" in pt and abs(math.hypot(fnum(pt["x"]) - h, fnum(pt["y"]) - k) - r) < 0.012 * 2 * r:
                px_, py_ = fnum(pt["x"]), fnum(pt["y"])
            fig.line(h, k, px_, py_, RED, 1.8, "5 4", back=False)
            fig.dot(px_, py_, RED, 3.6)
            fig.label((h + px_) / 2, (k + py_) / 2, f"r = {pretty(r)}", RED, 13, True, prefer=0)
        if "center" in show or "centre" in show:
            fig.dot(h, k)
            fig.label(h, k, pt_label("C", h, k), prefer=1)
    elif shape == "parabola":
        fx, fy = (h + sgn * p, k) if hor else (h, k + sgn * p)
        if "latus" in show:
            q = (h + sgn * p, k + 2 * p, h + sgn * p, k - 2 * p) if hor else (h + 2 * p, k + sgn * p, h - 2 * p, k + sgn * p)
            fig.line(q[0], q[1], q[2], q[3], RED, 1.6, "5 4", back=False)
        if "vertex" in show or "vertices" in show:
            fig.dot(h, k)
            fig.label(h, k, pt_label("V", h, k), prefer=1 if hor and sgn > 0 else 0)
        if "focus" in show or "foci" in show:
            fig.dot(fx, fy, RED)
            fig.label(fx, fy, pt_label("F", fx, fy), RED, prefer=1)
        if "axis" in show:
            fig.ray(h, k, 1 if hor else 0, 0 if hor else 1, GREY, 1.2, "4 4", both=True)
    elif shape in ("ellipse", "hyperbola"):
        if "nodims" not in show:
            if hor:
                fig.dim(h, k, h + c, k, (0, 16), f"c = {pretty(c)}", RED)
                fig.dim(h, k, h + a, k, (0, 36), f"a = {pretty(a)}", BLUE)
                if shape == "ellipse":
                    fig.dim(h, k, h, k + b, (-24, 0), f"b = {pretty(b)}", GREEN)
                else:
                    fig.dim(h + a, k, h + a, k + b, (0, 0), f"b = {pretty(b)}", GREEN)
            else:
                fig.dim(h, k, h, k + c, (16, 0), f"c = {pretty(c)}", RED)
                fig.dim(h, k, h, k + a, (36, 0), f"a = {pretty(a)}", BLUE)
                if shape == "ellipse":
                    fig.dim(h, k, h + b, k, (0, 24), f"b = {pretty(b)}", GREEN)
                else:
                    fig.dim(h, k + a, h + b, k + a, (0, 0), f"b = {pretty(b)}", GREEN)
        vx = [(h - a, k), (h + a, k)] if hor else [(h, k - a), (h, k + a)]
        fo = [(h - c, k), (h + c, k)] if hor else [(h, k - c), (h, k + c)]
        cv = [(h, k - b), (h, k + b)] if hor else [(h - b, k), (h + b, k)]
        fig.dot(h, k, "#374151", 3.4)
        if h or k:
            fig.label(h, k, pt_label("C", h, k), "#374151", 12, prefer=1)
        if "foci" in show or "focus" in show:
            for n, (fx, fy) in enumerate(fo, 1):
                fig.dot(fx, fy, RED)
                fig.label(fx, fy, pt_label(f"F{n}", fx, fy), RED, prefer=1)
        if "vertices" in show or "vertex" in show:
            for n, (vx_, vy_) in enumerate(vx, 1):
                fig.dot(vx_, vy_)
                fig.label(vx_, vy_, pt_label(f"V{n}", vx_, vy_), prefer=0)
        if shape == "ellipse" and ("covertices" in show or "co-vertices" in show):
            for n, (cx_, cy_) in enumerate(cv, 1):
                fig.dot(cx_, cy_, GREEN)
                fig.label(cx_, cy_, pt_label(f"B{n}", cx_, cy_), GREEN, prefer=0)
        if shape == "hyperbola" and ("covertices" in show or "co-vertices" in show):
            for n, (cx_, cy_) in enumerate(cv, 1):
                fig.dot(cx_, cy_, GREEN, 3.4, True)
        if "latus" in show:
            for fx, fy in fo:
                half = b * b / a
                ends = [(fx, fy - half), (fx, fy + half)] if hor else [(fx - half, fy), (fx + half, fy)]
                fig.line(ends[0][0], ends[0][1], ends[1][0], ends[1][1], RED, 1.5, "5 4", back=False)
                if fx == fo[-1][0] and fy == fo[-1][1]:
                    for ex_, ey_ in ends:
                        fig.dot(ex_, ey_, RED, 3.2)
                        fig.label(ex_, ey_, f"({pretty(ex_)}, {pretty(ey_)})", RED, 12, prefer=0)
    # --- an optional point with its tangent and normal
    if pt and "x" in pt and "y" in pt:
        px0, py0 = fnum(pt["x"]), fnum(pt["y"])
        val, gx, gy = F(px0, py0)
        on = (gx or gy) and abs(val) / math.hypot(gx, gy) <= 0.012 * (x1 - x0)  # the point really lies on the curve
        if on:
            if g.get("tangent"):
                tx, ty = fig.ray(px0, py0, gy, -gx, RED, 1.8)
                nx, ny = fig.ray(px0, py0, gx, gy, GREEN, 1.6, "6 4")
                fig.label(tx, ty, "tangent", RED, 12, True, prefer=2)
                fig.label(nx, ny, "normal", GREEN, 12, True, prefer=2)
            if "focallines" in show and shape in ("ellipse", "hyperbola"):
                for n_, (fx_, fy_) in enumerate(fo, 1):
                    fig.line(px0, py0, fx_, fy_, "#7c3aed", 1.8, back=False)
                    fig.label((px0 + fx_) / 2, (py0 + fy_) / 2, f"PF{n_} = {pretty(math.hypot(px0 - fx_, py0 - fy_))}", "#7c3aed", 13, True, prefer=0)
            fig.dot(px0, py0, RED, 4.6)
            fig.label(px0, py0, pt_label(str(pt.get("label") or "P"), px0, py0), RED, 13, True, prefer=0)
    return fig.svg(eq, info)


def param_eval(expr, t):
    s = str(expr).lower().replace("^", "**").replace("\u00d7", "*")
    if len(s) > 90 or not re.fullmatch(r"[0-9a-z+\-*/().,\s]+", s) or not all(w in FN or w == "t" for w in re.findall(r"[a-z]+", s)):
        raise ValueError("expression not allowed")
    s = re.sub(r"(\d)\s*([a-z(])", r"\1*\2", s)
    s = re.sub(r"\)\s*([a-z0-9(])", r")*\1", s)
    s = re.sub(r"(?<![\w.])(\d+)(?![\w.])", r"\1.0", s)
    return float(eval(s, {"__builtins__": {}}, dict(FN, t=t)))


def pretty_expr(e):
    e = str(e).replace("**", "^").replace("*", "\u00b7").replace("sqrt", "\u221a").replace("pi", "\u03c0")
    return re.sub(r"\^(\d)", lambda m: "\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079"[int(m.group(1)) - 2] if m.group(1) not in "01" else "^" + m.group(1), e).replace("-", "\u2212")


def param_svg(g):
    """Exact SVG of a parametric curve x(t), y(t) with arrows showing the direction of travel and marked t-values."""
    t0, t1 = fnum(g.get("tmin"), -1e4, 1e4), fnum(g.get("tmax"), -1e4, 1e4)
    if not t0 < t1:
        raise ValueError("t range")
    xs, ys, ts = [], [], []
    for i in range(401):
        t = t0 + (t1 - t0) * i / 400
        try:
            x, y = param_eval(g["x"], t), param_eval(g["y"], t)
        except (ZeroDivisionError, OverflowError, ValueError):
            continue
        if abs(x) < 1e6 and abs(y) < 1e6:
            xs.append(x), ys.append(y), ts.append(t)
    if len(xs) < 50:
        raise ValueError("curve could not be drawn")
    x0, x1, y0, y1 = min(xs + [0]), max(xs + [0]), min(ys + [0]), max(ys + [0])
    if x1 - x0 < 1e-9 or y1 - y0 < 1e-9 or (x1 - x0) > 40 * (y1 - y0) or (y1 - y0) > 40 * (x1 - x0):
        raise ValueError("shape too stretched to draw")
    px, py = 0.14 * (x1 - x0), 0.14 * (y1 - y0)
    fig = Fig(x0 - px, x1 + px, y0 - py, y1 + py, str(g.get("title") or "Parametric curve"))
    fig.axes(ticks=True)
    fig.path(list(zip(xs, ys)), BLUE, 2.8)
    n = len(xs)
    for f in (0.25, 0.55, 0.85):
        j = max(1, min(n - 1, int(n * f)))
        fig.arrow_at(xs[j], ys[j], xs[j] - xs[j - 1], ys[j] - ys[j - 1])
    marks = [m for m in (g.get("marks") or []) if isinstance(m, (int, float)) and t0 - 1e-9 <= m <= t1 + 1e-9][:5]
    for m in marks:
        try:
            mx, my = param_eval(g["x"], m), param_eval(g["y"], m)
        except (ZeroDivisionError, OverflowError, ValueError):
            continue
        fig.dot(mx, my, RED)
        fig.label(mx, my, f"t = {pretty(m)}  ({pretty(mx)}, {pretty(my)})", RED, 12, True)
    return fig.svg(f"x = {pretty_expr(g['x'])},   y = {pretty_expr(g['y'])}",
                   f"for t from {pretty(t0)} to {pretty(t1)}   (arrows show the direction as t increases)")


def draw_figures(cid, no, diagrams):
    """Turns 'conic' and 'parametric' diagrams into SVG files in courses/images and picture entries the reader already shows."""
    out, n = [], 0
    for g in diagrams:
        if g.get("type") not in ("conic", "parametric"):
            out.append(g)
            continue
        try:
            svg = conic_svg(g) if g["type"] == "conic" else param_svg(g)
        except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError, AttributeError, SyntaxError, NameError):
            continue
        n += 1
        name = f"{cid}-l{no:02d}-fig{n}"
        os.makedirs(IMG_DIR, exist_ok=True)
        open(f"{IMG_DIR}/{name}.svg", "w", encoding="utf-8").write(svg)
        cap = str(g.get("caption") or g.get("title") or "")
        out.append({"type": "image", "file": name, "title": cap, "alt": str(g.get("title") or cap), "priority": 10,
                    "kind": "drawn by code", "after": g.get("after") if isinstance(g.get("after"), int) else None, "code": True})
        note(f"Drew {name} exactly (no AI picture needed)")
    return out


STYLE = ("Style: clean modern textbook illustration on a plain white background, soft natural colours with strong "
         "contrast, large easy-to-read sans-serif text, uncluttered, landscape orientation (4:3), high resolution. "
         "No watermark, no decorative border, no extra words.")
PHOTO_STYLE = "Style: realistic, well-lit, sharp photograph with natural colours, landscape orientation (4:3). No text, no watermark, no logos."


def build_prompt(g):
    """The ready-to-paste prompt for an AI image maker. Edit image-style.txt in the repo to change the style."""
    kind, subject = g.get("kind", "labelled diagram"), g.get("subject") or g.get("title", "")
    if "photo" in kind.lower():
        return f"Create a realistic photograph for a school lesson: {subject}\n\n{PHOTO_STYLE}"
    style = STYLE
    if os.path.exists("image-style.txt"):
        style = open("image-style.txt", encoding="utf-8").read().strip() or STYLE
    parts = [f"Create a clear, accurate educational {kind} for secondary-school students.", f"Show: {subject}"]
    if g.get("layout"):
        parts.append(f"Layout: {g['layout']}")
    if g.get("labels"):
        parts.append("The only text allowed in the picture is these labels, each spelled exactly as written between the quotes, "
                     "in large, clear sans-serif letters, each joined by a thin straight line to the correct part:\n"
                     + "\n".join(f'- "{l}"' for l in g["labels"]) + "\nNo title, no caption, no numbers, no other words.")
    else:
        parts.append("Do not put any text in the picture.")
    parts.append(style)
    return "\n\n".join(parts)


def plan_images(cid, no, d, kept):
    """Pictures this lesson really needs (often none). A list (maybe empty), or None if the model call failed."""
    digest = "\n".join(f"{i}. {x['heading']}: {x['body'][:500]}" for i, x in enumerate(d["sections"]))
    known = ("Pictures already added to this lesson: " + "; ".join(g.get("title", "") for g in kept) +
             ". Do not suggest these again.") if kept else ""
    q = ask(IMG_PLAN.replace("@T@", cid).replace("@L@", d["title"]).replace("@D@", digest).replace("@K@", known),
            max_tokens=2000)
    if not isinstance(q, dict):
        return None
    out, names = [], {g["file"] for g in kept if g.get("file")}
    for x in q.get("images") or []:
        if not isinstance(x, dict) or not x.get("caption") or not x.get("subject"):
            continue
        base = f"{cid}-l{no:02d}-" + (slug(str(x.get("picture_title") or x["caption"]))[:40].strip("-") or "picture")
        name, n = base, 2
        while name in names:
            name, n = f"{base}-{n}", n + 1
        names.add(name)
        labels, after = x.get("labels"), x.get("after")
        try:
            priority = max(1, min(10, int(float(x.get("priority", 6)))))
        except (TypeError, ValueError):
            priority = 6
        out.append({"type": "image", "file": name, "title": str(x["caption"]), "alt": str(x["caption"]),
                    "priority": priority,
                    "picture_title": str(x.get("picture_title", "")), "kind": str(x.get("kind", "labelled diagram")),
                    "subject": str(x["subject"]), "layout": str(x.get("layout", "")),
                    "labels": [str(l) for l in labels][:12] if isinstance(labels, list) else [],
                    "after": after if isinstance(after, int) else None})
    return out[:3]


CF_ID = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
CF_ENABLED = os.environ.get("USE_CLOUDFLARE", "") == "1" and bool(CF_ID and CF_TOKEN)  # off by default
CF_MODEL = os.environ.get("CF_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell")
CF_MAX = int(os.environ.get("CF_MAX_IMAGES", "40"))  # pictures drawn per run
cf_off = False
cf_fail = 0


def cf_image(prompt, steps=6):
    """One picture from Cloudflare Workers AI as bytes, or None. Stops for the run when the free allowance is used up."""
    global cf_off, cf_fail
    if cf_off or not CF_ENABLED:
        return None
    req = urllib.request.Request(f"https://api.cloudflare.com/client/v4/accounts/{CF_ID}/ai/run/{CF_MODEL}",
                                 json.dumps({"prompt": prompt[:2000], "steps": steps}).encode(),
                                 {"Authorization": "Bearer " + CF_TOKEN, "Content-Type": "application/json",
                                  "User-Agent": "school-course-generator/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            img = base64.b64decode(json.load(r)["result"]["image"])
            cf_fail = 0
            return img
    except urllib.error.HTTPError as e:
        body = e.read()[:300]
        note(f"Cloudflare error {e.code}: " + body.decode("utf-8", "ignore")[:200])
        if e.code in (401, 403, 429) or b"4006" in body or b"daily" in body.lower():
            cf_off = True
    except (KeyError, TypeError, ValueError, urllib.error.URLError, OSError):
        note("Cloudflare gave no picture (unexpected reply or network problem)")
    cf_fail += 1
    if cf_fail >= 5 and not cf_off:
        cf_off = True
        note("Stopped drawing: 5 Cloudflare failures in a row (see the first error above)")
    return None


VISION_MODEL = os.environ.get("VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct")
VISION_TPM = int(os.environ.get("VISION_TOKENS_PER_MINUTE", "15000"))
VISION_LABELS = """This picture should be a labelled educational diagram. The ONLY text it should contain are these labels: @L@.
Read every word visible in the image carefully. Reply as JSON: {"text_found": [every word or phrase you can read], "all_present": true only if every label above appears and is spelled exactly right, "misspelled": [labels that are missing, misspelled or garbled], "extra_words": true if the image contains other words, titles or numbers that are not in the list, "reason": "one short sentence"}"""


def see(prompt, jpeg):
    """Asks the vision model about a picture. A dict, or None if it could not answer."""
    global used
    url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()
    for key in KEYS:
        if (VISION_MODEL, key) in dead:
            continue
        body = json.dumps({"model": VISION_MODEL, "temperature": 0, "max_completion_tokens": 500,
                           "response_format": {"type": "json_object"},
                           "messages": [{"role": "user", "content": [{"type": "text", "text": prompt + "\nReply with valid JSON only."},
                                                                      {"type": "image_url", "image_url": {"url": url}}]}]}).encode()
        for _ in range(2):
            req = urllib.request.Request(URL, body, {"Authorization": "Bearer " + key, "Content-Type": "application/json",
                                                     "User-Agent": "school-course-generator/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    data = json.load(r)
                tokens = data.get("usage", {}).get("total_tokens", 1800)
                used += tokens
                time.sleep(tokens * 60 / VISION_TPM)
                return json.loads(data["choices"][0]["message"]["content"])
            except urllib.error.HTTPError as e:
                txt = e.read()[:300].lower()
                if e.code == 429 and not (b"per day" in txt or b"tpd" in txt):
                    time.sleep(float(e.headers.get("retry-after") or 20) + 1)
                else:
                    print("Vision check unavailable:", e.code)
                    dead.add((VISION_MODEL, key))
                    break
            except (json.JSONDecodeError, KeyError, TypeError, urllib.error.URLError):
                time.sleep(3)
    return None


def labels_ok(jpeg, labels):
    """True if the labels in the picture are all present and spelled right, False if not, None if it could not be checked."""
    r = see(VISION_LABELS.replace("@L@", "; ".join(f'"{l}"' for l in labels)), jpeg)
    if not isinstance(r, dict):
        return None
    ok = bool(r.get("all_present")) and not r.get("misspelled") and not r.get("extra_words")
    print("  labels", "ok" if ok else "wrong: " + str(r.get("misspelled") or r.get("reason", ""))[:90])
    return ok


def hue_name(h):
    for lim, name in ((15, "red"), (45, "orange"), (70, "golden yellow"), (160, "green"), (200, "teal"), (255, "blue"), (290, "purple"), (335, "pink")):
        if h < lim:
            return name
    return "red"


def cover_prompt(title, hue, plan=None):
    """Prompt for a 3D hardcover textbook mockup. Put the school name on one line in school.txt to print it on the cover."""
    plan = plan or {}
    elements = ", ".join(plan.get("elements") or []) or "a few simple, recognisable symbols of the subject"
    school = open("school.txt", encoding="utf-8").read().strip().splitlines()[:1] if os.path.exists("school.txt") else []
    lines = ["Create a high-quality 3D mockup of a hardcover school textbook standing at a slight angle, showing the front cover and the spine, with a soft studio shadow on a plain light background (portrait orientation, 3:4).",
             f"The front cover is a rich, colourful, detailed digital illustration in a friendly educational style, with a {hue_name(hue)} colour palette, showing a lively scene built around: {elements}.",
             "Use exactly this text on the cover, spelled exactly as written, in large, bold, clear capital letters:",
             f'- Main title at the top: "{title.upper()}"']
    if plan.get("subtitle"):
        lines.append(f'- Subtitle under it, smaller: "{plan["subtitle"]}"')
    if school and school[0].strip():
        lines.append(f'- Small line at the bottom: "{school[0].strip()}"')
    lines.append(f'The spine shows "{title.upper()}" running vertically. Do not add any other text, author names, logos or watermarks.')
    return "\n".join(lines)


COVERQ = """School course: "@T@". Reply as JSON: {"subtitle": "a short catchy subtitle of 5 to 10 words, for example Exploring life from molecules to ecosystems", "elements": ["8 to 10 specific things that are typical of this subject and look good in a colourful illustration, for example a DNA double helix, a microscope, a frog"]}"""


def plan_covers(entries):
    """A subtitle and illustration ideas for each course cover, written once per course."""
    for title, _, flags in entries:
        cid = slug(title)
        c = load(f"courses/html/{cid}/course.json", None)
        if not c or "cover_plan" in c or "delete" in flags or have_cover(cid):
            continue
        r = ask(fill(COVERQ, T=c["title"]), max_tokens=600)
        if isinstance(r, dict) and r.get("elements"):
            c["cover_plan"] = {"subtitle": str(r.get("subtitle", ""))[:90], "elements": [str(x) for x in r["elements"]][:10]}
            save(f"courses/html/{cid}/course.json", c)


def have_cover(cid):
    return any(os.path.exists(f"{IMG_DIR}/cover-{cid}.{e}") for e in EXTS)


def make_cover(title, cid, course, cpath):
    """A cover picture for the course, drawn once in the course colour."""
    if "cover" in course or cf_off or not CF_ENABLED:
        return
    img = cf_image(cover_prompt(title, course["theme"]["hue"], course.get("cover_plan")))
    if img:
        os.makedirs(IMG_DIR, exist_ok=True)
        open(f"{IMG_DIR}/cover-{cid}.jpg", "wb").write(img)
        course["cover"] = f"cover-{cid}"
        save(cpath, course)
        STATS["covers"] += 1
        note(f"Drew cover for {cid}")


def have(name):
    return any(os.path.exists(f"{IMG_DIR}/{name}.{e}") for e in EXTS)


def enrich(title, cid, no, d, keep=()):
    """Adds the drawn diagrams and picture requests a lesson is missing. True if anything changed."""
    changed = False
    if "diagrams" not in d:
        dg = make_diagrams(title, d)
        if dg is not None:
            d["diagrams"], changed = draw_figures(cid, no, dg), True
    if d.get("images_version") != 5:
        imgs = [g for g in d.get("diagrams", []) if g.get("type") == "image"]
        kept = [g for g in imgs if g.get("file") and have(g["file"])] + list(keep)  # pictures you already uploaded stay
        rest = [g for g in d.get("diagrams", []) if g.get("type") != "image"]
        d["diagrams"] = kept + rest
        changed = changed or len(imgs) != len(kept)
        new = plan_images(cid, no, d, kept)
        if new is not None:
            d["diagrams"] = kept + new + rest
            d["images_version"], changed = 5, True
    return changed


def collect(entries):
    """Pictures still missing, the best ones per course within its cap. Returns (todo, number already uploaded)."""
    todo, done = [], 0
    for title, _, flags in entries:
        cap = next((int(f.split("=")[1]) for f in flags if re.fullmatch(r"images=\d+", f)), IMAGES_PER_COURSE)
        c = load(f"courses/html/{slug(title)}/course.json", None)
        have_n, pending = 0, []
        for i, les in enumerate((c or {}).get("lessons", []), 1):
            lp = f"courses/html/{slug(title)}/{les['file']}" if les["file"] else ""
            d = load(lp, None) if lp else None
            for g in (d or {}).get("diagrams", []):
                if g.get("type") == "image" and g.get("file"):
                    if have(g["file"]):
                        have_n += 0 if g.get("code") else 1
                    elif g.get("subject") and g.get("priority", 6) >= 5:
                        pending.append((i, c["title"], les["title"], g, lp, d))
        done += have_n
        best = sorted(pending, key=lambda t: (-t[3].get("priority", 6), t[0]))[:max(0, cap - have_n)]
        todo += [(ct, i, lt, g, lp, d) for i, ct, lt, g, lp, d in sorted(best, key=lambda t: t[0])]
    return todo, done


def make_pictures(entries):
    """Draws the pending pictures with Cloudflare Workers AI, best first. Any that fail stay on your list."""
    if not CF_ENABLED or cf_off:
        return
    os.makedirs(IMG_DIR, exist_ok=True)
    todo, _ = collect(entries)
    for ct, i, lt, g, lp, d in sorted(todo, key=lambda t: -t[3].get("priority", 6))[:CF_MAX]:
        if cf_off:
            break
        labelled = "label" in g.get("kind", "").lower() and bool(g.get("labels"))
        img, rejected = None, 0
        for attempt in range(3 if labelled else 1):
            pic = cf_image(build_prompt(g), steps=8 if labelled else 6)
            if not pic:
                break
            ok = labels_ok(pic, g["labels"]) if labelled else True
            if ok is False:
                rejected += 1
                STATS["label_retries"] += 1
            if ok is None:
                ok = True  # the vision model was not available, so keep the picture
            if ok:
                img = pic
                break
        if labelled and not img and rejected >= 3:
            STATS["label_gave_up"] += 1
            note(f"Labels never came out right for {g['file']}: left on your list")
        if img:
            open(f"{IMG_DIR}/{g['file']}.jpg", "wb").write(img)
            g["ai"] = True
            save(lp, d)
            STATS["pictures"] += 1
            note("Drew " + g["file"])
            time.sleep(1)


def write_requests(entries):
    """Writes courses/image-requests.md: only the pictures still waiting, each with its file name and prompt."""
    os.makedirs(IMG_DIR, exist_ok=True)
    readme = f"{IMG_DIR}/README.md"
    if not os.path.exists(readme):
        open(readme, "w", encoding="utf-8").write(
            "Upload lesson pictures here. File names must match courses/image-requests.md exactly "
            "(png, jpg, jpeg, webp or svg).\n")
    todo, done = collect(entries)
    covers = []
    for title, _, flags in entries:
        c = load(f"courses/html/{slug(title)}/course.json", None)
        if c and "delete" not in flags and not have_cover(slug(title)):
            covers.append((c["title"], slug(title), (c.get("theme") or {}).get("hue", 200), c.get("cover_plan")))
    lines = ["# Pictures to add", "", f"Waiting: **{len(todo)}** | Uploaded: **{done}** | Covers waiting: **{len(covers)}**", ""]
    if covers:
        lines += ["## Course covers", "", "Upload each cover into `courses/images` with the exact name. It shows as a book on the course card, the course page and the lesson banner on wide screens.", ""]
        for ct, cid, hue, plan in covers:
            lines += [f"### {ct}", "", "Save as:", "```", f"cover-{cid}.jpg", "```", "Prompt:", "```", cover_prompt(ct, hue, plan), "```", ""]
    last = (None, None)
    for ct, i, lt, g, _lp, _d in todo:
        if last[0] != ct:
            lines += [f"## {ct}", ""]
        if last != (ct, i):
            lines += [f"### Lesson {i}: {lt}", ""]
        last = (ct, i)
        lines += ["Save as:", "```", g["file"] + ".png", "```", "Prompt:", "```", build_prompt(g), "```", ""]
    if SHARED_WRITES:
        open("courses/image-requests.md", "w", encoding="utf-8").write("\n".join(lines))


def listed_lessons(syllabus):
    """Lessons written one per line as '1. Title | what it covers' are used exactly as written (no AI, no reordering)."""
    out = []
    for line in syllabus.splitlines():
        m = re.match(r"^\s*(?:lesson\s*)?\d+\s*[.):-]\s*(.+?)\s*(?:\|\s*(.*?))?\s*$", line, re.I)
        if m and m.group(1):
            out.append({"title": m.group(1).strip(), "focus": (m.group(2) or "").strip(), "file": None})
    return out if len(out) >= 3 else []


def make_outline(title, notes, syllabus):
    fixed = listed_lessons(syllabus)
    if fixed:
        return fixed
    prompt = (OUTLINE_SYL.format(t=title, s=syllabus[:7000]) if syllabus
              else OUTLINE.format(t=title, n=notes or "none", k=PER_COURSE))
    out = ask(prompt, max_tokens=6000)
    lessons = []
    for x in (out or {}).get("lessons", []):
        if isinstance(x, str):
            x = {"title": x}
        if isinstance(x, dict) and x.get("title"):
            lessons.append({"title": x["title"], "focus": x.get("focus", ""), "file": None})
    return lessons


def slug(t):
    return re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-")


def parse(line):
    head, _, notes = line.partition("|")
    flags = {f.strip().lower() for f in re.findall(r"\[([\w=+\- ]+)\]", head)}
    return re.sub(r"\[[\w=+\- ]+\]", "", head).strip(), notes.strip(), flags




# ---- course storage: one course.json per HTML course (lessons and drafts live inside it) ----
COURSE_PART = re.compile(r"^courses/html/([^/]+)/(lesson|draft)-(\d+)\.json$")
COURSE_FILE = re.compile(r"^courses/html/([^/]+)/course\.json$")

def _read_json(p, default=None):
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else default

def _write_json(p, d):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1, ensure_ascii=False)
    os.replace(tmp, p)

# Writer jobs (JOB=writer1, writer2, ...) only write their own courses. The shared files
# (index, departments, knowledge, report, image list) are written by the setup and combine jobs.
THIS_JOB = os.environ.get("JOB", "").strip()  # set per workflow job: writer1, writer2, writer3, none
SHARED_WRITES = not THIS_JOB.startswith("writer")
PDF_WRITERS = {"writer4", "writer5", "writer6"}  # writers 1-3 build HTML courses, writers 4-6 build PDF books

def format_of(flags):
    """A course's format comes from the writer that builds it: writer4-6 = PDF, writer1-3 = HTML."""
    job = next((f[4:] for f in flags if f.startswith("job=")), "")
    return "pdf" if job in PDF_WRITERS else "html"

PDF_COURSES = set()  # courses tagged [PDF]: their working data is courses/pdf/<course>.json

def _course_json(cid):
    return f"courses/pdf/{cid}.json" if cid in PDF_COURSES else f"courses/html/{cid}/course.json"

def _write_course_bundle(cid, course):
    """course.json (lessons + their content) plus the two small files: pictures.json and info.json."""
    d = f"courses/html/{cid}"
    _write_json(f"{d}/course.json", course)
    pics = []
    for i, les in enumerate(course.get("lessons", []), 1):
        for g in (les.get("data") or {}).get("diagrams", []):
            if g.get("type") == "image":
                pics.append({"lesson": i, "file": g.get("file"), "caption": g.get("caption"), "status": g.get("status", "ready")})
    _write_json(f"{d}/pictures.json", pics)
    lessons = course.get("lessons", [])
    _write_json(f"{d}/info.json", {"id": cid, "title": course.get("title"), "theme": course.get("theme"),
                                   "total": len(lessons), "ready": sum(1 for l in lessons if l.get("data"))})

def load(p, default=None):
    m = COURSE_PART.match(p)
    if m:  # a lesson or draft inside course.json
        cid, kind, num = m.group(1), m.group(2), int(m.group(3))
        course = _read_json(_course_json(cid), {}) or {}
        lessons = course.get("lessons", [])
        if num < 1 or num > len(lessons):
            return default
        entry = lessons[num - 1]
        val = entry.get("data") if kind == "lesson" else entry.get("draft")
        return val if val is not None else default
    m = COURSE_FILE.match(p)
    if m and m.group(1) in PDF_COURSES:
        return _read_json(_course_json(m.group(1)), default)
    return _read_json(p, default)

def save(p, d):
    m = COURSE_PART.match(p)
    if m:
        cid, kind, num = m.group(1), m.group(2), int(m.group(3))
        course = _read_json(_course_json(cid), {}) or {"lessons": []}
        lessons = course.setdefault("lessons", [])
        while len(lessons) < num:
            lessons.append({"title": "", "file": ""})
        entry = lessons[num - 1]
        if kind == "lesson":
            entry["data"] = d
            entry.pop("draft", None)  # a finished lesson no longer needs its draft
        else:
            entry["draft"] = d
        if cid in PDF_COURSES:
            _write_json(_course_json(cid), course)
        else:
            _write_course_bundle(cid, course)
        return
    m = COURSE_FILE.match(p)
    if m:  # the whole course: keep any lesson content the in-memory copy does not have yet
        cid = m.group(1)
        existing = _read_json(_course_json(cid), {}) or {}
        old = existing.get("lessons", [])
        for i, entry in enumerate(d.get("lessons", [])):
            if i < len(old):
                for key in ("data", "draft", "tex"):
                    if key not in entry and key in old[i]:
                        entry[key] = old[i][key]
        if cid in PDF_COURSES:
            _write_json(_course_json(cid), d)
        else:
            _write_course_bundle(cid, d)
        return
    os.makedirs(os.path.dirname(p), exist_ok=True)
    json.dump(d, open(p, "w", encoding="utf-8"), indent=1, ensure_ascii=False)


def dkey(t):
    """Matching key for a department name: ignores capitals, spaces, '&', brackets and the words Education/and/of/the."""
    t = re.sub(r"\([^)]*\)", " ", str(t).lower().replace("&", " and "))
    skip = {"education", "and", "of", "the"}
    return "-".join(w for w in re.split(r"[^a-z0-9]+", t) if w and w not in skip)


_DEPTS = None


def school_departments():
    """departments.txt as [{id, name, full, faculty, keys}]. '## Faculty' lines group the departments under them;
    a line is 'Short name | Full official name (degree)'. Course tags may use the short or the full name."""
    global _DEPTS
    if _DEPTS is not None:
        return _DEPTS
    out, faculty = [], ""
    if os.path.exists("departments.txt"):
        for raw in open("departments.txt", encoding="utf-8"):
            line = raw.strip()
            if line.startswith("##"):
                faculty = line.lstrip("#").strip()
                continue
            if not line or line.startswith("#"):
                continue
            name, _, full = line.partition("|")
            name, full = name.strip(), full.strip()
            did = slug(name)
            if not did or did == "general" or any(d["id"] == did for d in out):
                continue
            keys = [dkey(name)] + [dkey(p) for p in re.sub(r"\([^)]*\)", " ", full).split("/")]
            for part in re.findall(r"\(([^)]*)\)", full):
                keys += [dkey(p) for p in part.split("/") if "&" in p]
            out.append({"id": did, "name": name, "full": full or name, "faculty": faculty,
                        "keys": sorted({k for k in keys if k})})
    _DEPTS = out
    return out


def resolve_dept(x):
    k = dkey(x)
    for d in school_departments():
        if k in d["keys"]:
            return d["id"]
    return slug(x)


def depts_of(flags):
    d = next((f[5:].split("+") for f in flags if f.startswith("dept=")), [])
    return sorted({resolve_dept(x) for x in d if slug(x)}) or ["general"]


def write_departments(entries):
    """courses/departments.json: every department in departments.txt (even with no courses yet),
    plus any other department a course tag mentions."""
    out = [dict(d) for d in school_departments()]
    known = {d["id"] for d in out}
    for _, _, flags in entries:
        for d in depts_of(flags):
            if d != "general" and d not in known:
                known.add(d)
                nm = d.replace("-", " ").title()
                out.append({"id": d, "name": nm, "full": nm, "faculty": "Other", "keys": [dkey(d)]})
    if SHARED_WRITES:
        save("courses/departments.json", out)


def write_knowledge(entries):
    """site/knowledge.json: a compact map of the whole site (courses, lessons, summaries, key terms) for the Study AI page."""
    def cut(t, n):
        t = " ".join(str(t or "").split())
        return t if len(t) <= n else t[:n - 1].rstrip() + "…"
    site = load("site.json", {}) or {}
    depts = load("courses/departments.json", []) or []
    courses = []
    for title, _, flags in entries:
        cid = slug(title)
        c = load(f"courses/html/{cid}/course.json", None)
        if not c:
            continue
        lessons = []
        for i, l in enumerate(c.get("lessons", []), 1):
            item = {"n": i, "title": cut(l.get("title"), 120), "ready": bool(l.get("file"))}
            if l.get("file"):
                item["file"] = l["file"]
            d = load(f"courses/html/{cid}/{l['file']}", None) if l.get("file") else None
            if d:
                terms = []
                for t in d.get("key_terms") or []:
                    name = t.get("term") if isinstance(t, dict) else t
                    if name:
                        terms.append(cut(name, 40))
                item.update({"summary": cut(d.get("summary"), 300),
                             "objectives": [cut(o, 140) for o in (d.get("objectives") or [])[:5]],
                             "terms": terms[:12],
                             "headings": [cut(x.get("heading"), 60) for x in (d.get("sections") or [])[:10] if isinstance(x, dict)]})
            elif l.get("focus"):
                item["summary"] = cut(l.get("focus"), 300)
            lessons.append(item)
        courses.append({"id": cid, "title": cut(c.get("title") or title, 120), "depts": depts_of(flags),
                        "ready": sum(1 for l in lessons if l["ready"]), "total": len(lessons), "lessons": lessons})
    if SHARED_WRITES: save("site/knowledge.json", {"built": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
                                 "site": {k: site.get(k) for k in ("name", "short", "school", "tagline") if site.get(k)},
                                 "departments": depts, "courses": courses})


def write_report(entries):
    todo, done = collect(entries)
    lines = ["# Last run report", "", time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()), "",
             f"- Groq keys: {len(KEYS)} | model: {', '.join(MODELS)}",
             f"- Cloudflare account ID: {'set' if CF_ID else 'MISSING'} | Cloudflare token: {'set' if CF_TOKEN else 'MISSING'}",
             f"- Cloudflare drawing: {'ON' if CF_ENABLED else 'OFF (you upload the pictures yourself)'}" + (" (stopped for today: free allowance used up or access refused)" if cf_off else ""),
             f"- Covers drawn this run: {STATS['covers']} | pictures drawn: {STATS['pictures']} | label redraws: {STATS['label_retries']} | gave up on labels: {STATS['label_gave_up']}",
             f"- Glitches caught and rewritten: {STATS['glitches']} | tokens used: {used}",
             f"- Lessons finished this run: {STATS['lessons_done']} | lessons skipped (will be retried): {STATS['lessons_skipped']}",
             f"- Why the run stopped: {STATS['stop'] or 'finished all it could'}",
             f"- Pictures waiting: {len(todo)} | already done: {done}", "", "## What happened", ""]
    lines += [f"- {m}" for m in REPORT[-60:]] or ["- Nothing to report."]
    os.makedirs("courses", exist_ok=True)
    if SHARED_WRITES:
        open("courses/run-report.md", "w", encoding="utf-8").write("\n".join(lines) + "\n")


def main():
    lines_in = [l for l in open("courses.txt", encoding="utf-8") if l.strip() and not l.lstrip().startswith("#")]
    gflags = {f for l in lines_in if l.lstrip().startswith("@") for f in re.findall(r"[\w=-]+", l.lower())}  # "@clear-ai" applies to all courses
    entries = [(t, n, f | {g for g in gflags if not (g.startswith("images=") and any(x.startswith("images=") for x in f))})
               for t, n, f in (parse(l) for l in lines_in if not l.lstrip().startswith("@"))]
    made, index = 0, []
    try:
        moved = migrate_old_courses()  # converts any old-layout course folder; does nothing once converted
        if moved:
            note("Moved to the new layout: " + ", ".join(moved))
        note("Cloudflare drawing: " + ("ON" if CF_ENABLED else "OFF - pictures and covers come from your uploads"))
        this_job = os.environ.get("JOB", "").strip()  # set per workflow job, e.g. writer1 or nvidia
        for title, notes, flags in entries:
            course_job = next((f[4:] for f in flags if f.startswith("job=")), "")
            if this_job and course_job != this_job:
                continue  # another job writes this course
            if "delete" in flags:
                delete_course(slug(title))
                continue
            cid = slug(title)
            if format_of(flags) == "pdf":
                PDF_COURSES.add(cid)  # before anything is loaded, so its data goes to courses/pdf/
            cpath = f"courses/html/{cid}/course.json"
            course = load(cpath, None)
            if not course:
                sp = f"syllabi/{cid}.txt"
                syllabus = open(sp, encoding="utf-8").read() if os.path.exists(sp) else ""
                lessons = make_outline(title, notes, syllabus)
                if not lessons:
                    continue
                course = {"title": title, "lessons": lessons}
                save(cpath, course)
            titles = [l["title"] for l in course["lessons"]]
            if "theme" not in course:
                taken = [t for t in (load(f"courses/html/{slug(x[0])}/course.json", {}).get("theme") for x in entries) if t]
                course["theme"] = theme_for(title, flags, taken)
                save(cpath, course)
            make_cover(title, cid, course, cpath)
            if "replan-images" in flags:
                replan_images(cid, course)
            if "clear-covers" in flags:
                clear_covers(cid, course)
            if "fix-examples" in flags:
                fix_examples(title, cid, course, flags)
            if "clear-ai" in flags:
                clear_ai(cid, course)
            if "repair" in flags:
                repair_lessons(title, cid, course, flags)
            for no, les in enumerate(course["lessons"], 1):  # add diagrams and picture requests to older lessons
                lp = f"courses/html/{cid}/{les['file']}" if les["file"] else ""
                ld = load(lp, None) if lp else None
                if ld and "sections" in ld and ("diagrams" not in ld or ld.get("images_version") != 5) and not ("rewrite" in flags and "objectives" not in ld):
                    if used > BUDGET or time.time() - START > MAX_MIN * 60:
                        raise Stop("Token or time budget for this run is used up")
                    if enrich(title, cid, no, ld):
                        save(lp, ld)
                        print("Updated diagrams and picture list for", lp)
            if format_of(flags) == "pdf":
                def _tex_budget_ok():
                    return not (used > BUDGET or time.time() - START > MAX_MIN * 60)
                tex_made, _ = texbook.tex_course(cid, title, course.get("theme"),
                                                 [l.get("title", "") for l in course["lessons"]],
                                                 lambda p: ask(p, as_json=False, max_tokens=6000), _tex_budget_ok,
                                                 rewrite="rewrite" in flags, maths="maths" in flags,
                                                 pages=texbook.page_range(flags))
                made += tex_made
                STATS["lessons_done"] += tex_made
                continue
            for i, les in enumerate(course["lessons"], 1):
                old = load(f"courses/html/{cid}/{les['file']}", None) if les["file"] else None
                if les["file"] and not ("rewrite" in flags and old and "objectives" not in old):
                    continue  # [rewrite] redoes old-style lessons in the textbook style
                if used > BUDGET or time.time() - START > MAX_MIN * 60:
                    raise Stop("Token or time budget for this run is used up")
                dpath = f"courses/html/{cid}/draft-{i:02d}.json"
                models_seen.clear()
                d = write_lesson(title, i, len(titles), les, titles, flags, dpath)
                if not d:
                    STATS["lessons_skipped"] += 1
                    print("Skipped lesson", i, les["title"])
                    continue
                keep = [g for g in (old or {}).get("diagrams", []) if g.get("type") == "image" and g.get("file") and have(g["file"])]
                enrich(title, cid, i, d, keep)
                d["reviewed"] = False
                d["models"] = sorted(models_seen)
                les["file"] = f"lesson-{i:02d}.json"
                save(f"courses/html/{cid}/{les['file']}", d)
                save(cpath, course)
                if os.path.exists(dpath):
                    os.remove(dpath)
                made += 1
                STATS["lessons_done"] += 1
                print("Wrote", cid, les["file"], "- tokens used so far:", used)
            if format_of(flags) == "pdf":
                done = load(cpath, None) or {}
                build_pdf(cid, title, [l.get("data") for l in done.get("lessons", [])], f"courses/pdf/{cid}.pdf")
                print("Wrote PDF book courses/pdf/" + cid + ".pdf")
    except (DailyLimit, Stop) as e:
        STATS["stop"] = str(e)
        print(e, "- it will continue on the next run.")
    finally:
        if THIS_JOB == "none":  # setup and combine: rebuild every [PDF] book from its saved lessons (no AI calls)
            for title, _, flags in entries:
                if format_of(flags) == "pdf":
                    cid = slug(title)
                    PDF_COURSES.add(cid)
                    done = load(f"courses/html/{cid}/course.json", None) or {}
                    if any(l.get("tex") for l in done.get("lessons", [])):
                        try:
                            texbook.assemble(cid, title, done, f"courses/pdf/{cid}.pdf", "maths" in flags, texbook.page_range(flags))
                            print("Rebuilt LaTeX book", cid)
                        except Exception as e:
                            print("LaTeX rebuild stopped for", cid, "-", e)
                    elif done.get("lessons"):
                        try:
                            build_pdf(cid, title, [l.get("data") for l in done["lessons"]], f"courses/pdf/{cid}.pdf")
                            print("Rebuilt PDF book", cid)
                        except Exception as e:
                            print("PDF rebuild stopped for", cid, "-", e)
        for title, _, flags in entries:
            c = load(f"courses/html/{slug(title)}/course.json", None)
            if c:
                index.append({"id": slug(title), "title": c["title"], "total": len(c["lessons"]),
                              "ready": sum(1 for l in c["lessons"] if l["file"]), "theme": c.get("theme"), "depts": depts_of(flags),
                              "kind": "pdf" if format_of(flags) == "pdf" else "html",
                              "code": next((f[5:] for f in flags if f.startswith("code=")), "").upper(), "school": "school" in flags})
            else:
                # a course whose writer has not saved anything yet still shows on the site, with no lessons ready
                sp = os.path.join("syllabi", slug(title) + ".txt")
                total = sum(1 for l in open(sp, encoding="utf-8") if re.match(r"^\s*\d+\.", l)) if os.path.exists(sp) else 0
                index.append({"id": slug(title), "title": title, "total": total, "ready": 0,
                              "theme": {"hue": sum(map(ord, title)) % 360, "code": re.sub(r"[^A-Z0-9]", "", title.upper())[:4]},
                              "depts": depts_of(flags), "kind": "pdf" if format_of(flags) == "pdf" else "html",
                              "code": next((f[5:] for f in flags if f.startswith("code=")), "").upper(), "school": "school" in flags})
        if SHARED_WRITES: save("courses/index.json", index)
        write_departments(entries)
        try:
            write_knowledge(entries)
        except Exception as e:
            print("Study index stopped:", e)
        # covers and picture ideas are planned only for the courses this job writes
        mine = [e for e in entries if THIS_JOB and next((f[4:] for f in e[2] if f.startswith("job=")), "") == THIS_JOB]
        try:
            make_pictures(mine)
        except Exception as e:
            print("Picture drawing stopped:", e)
        try:
            plan_covers(mine)
        except Exception as e:
            print("Cover ideas stopped:", e)
        write_requests(entries)
        write_report(entries)
    print("Done:", made, "new lessons")


if __name__ == "__main__":
    sys.exit(main())
