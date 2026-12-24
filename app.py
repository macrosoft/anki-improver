from flask import Flask, render_template, request, jsonify, Response
import requests
import random
import re
import json
import os
import base64
import binascii
import mimetypes
from html.parser import HTMLParser
from html import escape as escape_html
from urllib.parse import quote
import uuid

# Some Windows Python installations do not register these image types.
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/avif", ".avif")

app = Flask(__name__)

# Настройки
ANKI_URL = "http://localhost:8765"
LM_BASE_URL = "http://localhost:9931"
LM_URL = f"{LM_BASE_URL}/v1/chat/completions"
DECK = ''
EXAMPLE_COUNT = 10
CARDS_TO_SELECT = 10
SETTINGS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")
DEFAULT_MODEL = ""

IMAGE_EXTENSIONS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
}
MAX_IMAGE_SIZE = 15 * 1024 * 1024


def load_settings():
    if os.path.exists(SETTINGS_FILE):
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"model": DEFAULT_MODEL, "deck": DECK}


def save_settings(settings):
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, ensure_ascii=False, indent=2)


def get_model():
    settings = load_settings()
    return settings.get("model", DEFAULT_MODEL)

def anki(action, **params):
    try:
        r = requests.post(
            ANKI_URL,
            json={
                "action": action,
                "version": 6,
                "params": params
            },
            timeout=10
        ).json()
        if r.get("error"):
            raise Exception(r["error"])
        return r["result"]
    except Exception as e:
        raise Exception(f"Anki Error: {str(e)}")

def llm_request(payload, timeout=300):
    r = requests.post(LM_URL, json=payload, timeout=timeout).json()
    if r.get("error"):
        msg = r["error"].get("message", r["error"]) if isinstance(r["error"], dict) else r["error"]
        raise Exception(f"LLM error: {msg}")
    if "choices" not in r or not r["choices"]:
        raise Exception(f"LLM error: unexpected response: {r}")
    return r

def llm_chat(payload, timeout=300, retries=1):
    """Send a chat completion; if the model returns empty content (e.g. the
    thinking mode spent the whole token budget), retry once with doubled budget."""
    for attempt in range(retries + 1):
        r = llm_request(payload, timeout=timeout)
        msg = r["choices"][0]["message"]
        content = (msg.get("content") or "").strip()
        if content:
            return r, content
        if attempt >= retries:
            reasoning = (msg.get("reasoning_content") or "")
            usage = r.get("usage", {})
            raise Exception(
                "LLM вернула пустой ответ: модель thinking исчерпала лимит токенов "
                f"(reasoning {len(reasoning)} знаков, ответ {usage.get('completion_tokens', '?')} токенов, "
                f"finish_reason: {r['choices'][0].get('finish_reason', '?')}). "
                "Отключите thinking сервером (llama-server: --reasoning off), "
                "если он вам не нужен."
            )
        payload = dict(payload, max_tokens=payload.get("max_tokens", 4096) * 2)

def extract_json(text, required_keys=None):
    """Extract the first valid JSON object from arbitrary LLM text.

    If required_keys is given, the object matching those keys (if any)
    is preferred over earlier objects in the text.
    """
    if not text:
        return None

    def get_candidates():
        try:
            yield json.loads(text)
        except (json.JSONDecodeError, TypeError):
            pass

        fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
        if fenced:
            try:
                yield json.loads(fenced.group(1))
            except (json.JSONDecodeError, TypeError):
                pass

        start = text.find("{")
        while start != -1:
            depth = 0
            in_string = False
            escaped = False
            for i in range(start, len(text)):
                ch = text[i]
                if in_string:
                    if escaped:
                        escaped = False
                    elif ch == "\\":
                        escaped = True
                    elif ch == '"':
                        in_string = False
                else:
                    if ch == '"':
                        in_string = True
                    elif ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            candidate = text[start:i + 1]
                            try:
                                yield json.loads(candidate)
                            except (json.JSONDecodeError, TypeError):
                                break
            start = text.find("{", start + 1)

    if not required_keys:
        required_keys = []

    fallback = None
    for obj in get_candidates():
        if not isinstance(obj, dict):
            continue
        if fallback is None:
            fallback = obj
        if all(key in obj for key in required_keys):
            return obj
    return fallback


def strip_html(text):
    text = text.replace("\n", "")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</?(p|div|li|h[1-6])[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<.*?>", "", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()

class ImageSrcParser(HTMLParser):
    """Collect image sources without trusting the rest of the card HTML."""

    def __init__(self):
        super().__init__()
        self.sources = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "img":
            return
        for name, value in attrs:
            if name.lower() == "src" and value:
                self.sources.append(value.strip())
                break


IMAGE_TAG_RE = re.compile(
    r"<img\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*>",
    re.IGNORECASE
)
QUOTED_SRC_ATTR_RE = re.compile(
    r"(?<![\w-])(\bsrc\s*=\s*)([\"'])(.*?)\2",
    re.IGNORECASE | re.DOTALL
)
UNQUOTED_SRC_ATTR_RE = re.compile(
    r"(?<![\w-])(\bsrc\s*=\s*)([^\s>]+)",
    re.IGNORECASE
)


def extract_image_sources(html_text):
    """Return image sources in their original HTML order."""
    sources = []
    for match in IMAGE_TAG_RE.finditer(html_text or ""):
        parser = ImageSrcParser()
        parser.feed(match.group(0))
        parser.close()
        if parser.sources:
            sources.append(parser.sources[0])
    return sources


def image_url(src):
    """Convert an image source to a URL that the browser can display."""
    if not src:
        return None
    if re.match(r"^https?://", src, re.IGNORECASE):
        return src
    if src.lower().startswith("data:image/"):
        return src
    if src.startswith("//"):
        return "https:" + src
    if not re.match(r"^[a-z][a-z0-9+.-]*:", src, re.IGNORECASE):
        # Anki media files are addressed by filename, not by local path.
        return "/api/media/" + quote(src, safe="")
    return None


def card_preview_html(html_text, strip_tags=False, highlight_src=None):
    """Build preview HTML while leaving each image at its original position."""
    images = []

    def replace_image(match):
        parser = ImageSrcParser()
        parser.feed(match.group(0))
        parser.close()
        src = parser.sources[0] if parser.sources else ""
        url = image_url(src)
        if not url:
            return ""
        token = f"ANKI_IMAGE_TOKEN_{len(images)}_9F27C1"
        images.append((token, url, src))
        return token

    prepared = IMAGE_TAG_RE.sub(replace_image, html_text or "")
    if strip_tags:
        prepared = strip_html(prepared)
    else:
        # Match the existing Back preview: show other HTML as text, but
        # restore only the sanitized image tags after escaping the text.
        prepared = escape_html(prepared).replace("\n", "<br>")

    for token, url, src in images:
        classes = "card-image target-image" if highlight_src is not None and src == highlight_src else "card-image"
        image = (
            f'<img class="{classes}" src="{escape_html(url, quote=True)}" '
            'alt="Изображение карточки" loading="lazy">'
        )
        prepared = prepared.replace(token, image)
    return prepared


def replace_image_source(html_text, old_src, new_src):
    """Replace one image source without changing the rest of the note HTML."""
    if not old_src:
        return None

    for match in IMAGE_TAG_RE.finditer(html_text or ""):
        parser = ImageSrcParser()
        parser.feed(match.group(0))
        parser.close()
        if not parser.sources or parser.sources[0] != old_src:
            continue

        tag = match.group(0)
        escaped_src = escape_html(new_src, quote=True)
        new_tag, count = QUOTED_SRC_ATTR_RE.subn(
            lambda m: f"{m.group(1)}{m.group(2)}{escaped_src}{m.group(2)}",
            tag,
            count=1
        )
        if not count:
            new_tag, count = UNQUOTED_SRC_ATTR_RE.subn(
                lambda m: f"{m.group(1)}{escaped_src}",
                tag,
                count=1
            )
        if count:
            return html_text[:match.start()] + new_tag + html_text[match.end():]
    return None


def decode_image_upload(filename, data):
    """Validate a browser upload and return its bytes and safe extension."""
    if not isinstance(filename, str) or not isinstance(data, str):
        raise ValueError("Некорректные данные изображения")

    extension = os.path.splitext(filename)[1].lower()
    if extension not in IMAGE_EXTENSIONS:
        raise ValueError("Поддерживаются PNG, JPG, GIF, WebP, AVIF и BMP")

    declared_mime = None
    payload = data
    if data.startswith("data:"):
        try:
            header, payload = data.split(",", 1)
        except ValueError:
            raise ValueError("Некорректная data URL изображения")
        declared_mime = header[5:].split(";", 1)[0].lower()
        if not declared_mime.startswith("image/"):
            raise ValueError("Можно загружать только изображения")

    try:
        image_bytes = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("Не удалось прочитать данные изображения")

    if not image_bytes:
        raise ValueError("Файл изображения пуст")
    if len(image_bytes) > MAX_IMAGE_SIZE:
        raise ValueError("Размер изображения не должен превышать 15 МБ")
    return image_bytes, extension


def ask_llm_worst_card(cards_info):
    cards_text = "\n".join(
        [f"{i+1}. Front: {c['front']} | Back: {c['back'].replace(chr(10), ' ')}" for i, c in enumerate(cards_info)]
    )

    system_prompt = (
        "You are an expert at evaluating Anki flashcard quality for English learners. "
        "Focus on irregular verbs: the front side shows the base verb and a good card's "
        "back shows its past simple and past participle. Keep analysis short. "
        "Do NOT list or enumerate verb conjugations or unrelated words."
    )

    prompt = f"""You are an expert at evaluating Anki flashcard quality.

Here are {CARDS_TO_SELECT} Anki cards from a deck (front / back):

{cards_text}

Pick the ONE card that is the WORST quality (unclear, wrong, or confusing)
and give a short reason why.

Reply ONLY with a JSON object:
{{
  "worst_index": <number 1 to {CARDS_TO_SELECT}>,
  "reason": "<short explanation>"
}}
"""
    
    _, content = llm_chat(
        {
            "model": get_model(),
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt}
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "max_tokens": 4096
        },
        timeout=300
    )
    
    parsed = extract_json(content, required_keys=["worst_index"])
    if isinstance(parsed, dict):
        return parsed
    if not content.strip():
        raise Exception("LLM вернула пустой ответ (возможно, модель thinking и исчерпала лимит токенов)")
    return {"worst_index": 1, "reason": "LLM failed to format output, defaulting to 1"}

def ask_llm_generate(front, good_examples):
    example_text = "\n---\n".join(
        [f"**Front:** {f}\n\n**Back:** {b.replace(chr(10), ' ')}" for f, b in good_examples]
    )

    system_prompt = (
        "You are an English teacher helping to improve Anki cards for learning English. "
        "The front side contains a word, phrase, or question. If it is an irregular "
        "verb, the back side must include its past simple and past participle along "
        "with the translation or explanation. Do NOT list or enumerate verb conjugations; "
        "just write the back for this card."
    )
    
    prompt = f"""
You are an English teacher helping to improve Anki cards.

Here are EXAMPLES of good, clear cards from the same deck:
{example_text}

Create a perfect "Back" answer for this new card:
Front: {front}

Rules:
1. Follow the style of the examples.
2. Be accurate.
3. Do not add markdown formatting like **bold** unless necessary.
4. Do not include links to images.
5. Return ONLY the text of the back side.
"""
    
    _, content = llm_chat(
        {
            "model": get_model(),
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt}
            ],
            "temperature": 0.5,
            "max_tokens": 4096
        },
        timeout=300
    )
    
    if not content:
        raise Exception("LLM вернула пустой ответ (возможно, модель thinking и исчерпала лимит токенов)")
    return content

@app.route('/api/models', methods=['GET'])
def models_api():
    try:
        r = requests.get(f"{LM_BASE_URL}/v1/models", timeout=10).json()
        models = []
        for m in r.get("data", []):
            models.append(m.get("id", m.get("name", "unknown")))
        return jsonify({"models": models})
    except Exception as e:
        return jsonify({"error": str(e), "models": []}), 500

@app.route('/api/decks', methods=['GET'])
def decks_api():
    try:
        deck_names = anki("deckNames")
        return jsonify({"decks": deck_names})
    except Exception as e:
        return jsonify({"error": str(e), "decks": []}), 500


@app.route('/api/media/<path:filename>', methods=['GET'])
def media_api(filename):
    try:
        mime_type, _ = mimetypes.guess_type(filename)
        if not mime_type or not mime_type.startswith("image/"):
            return jsonify({"error": "Можно запрашивать только изображения"}), 400

        # retrieveMediaFile is available in the Anki Connector versions
        # supported by this app and works with the active Anki profile.
        encoded = anki("retrieveMediaFile", filename=filename)
        if not encoded:
            return jsonify({"error": "Медиафайл не найден"}), 404
        return Response(base64.b64decode(encoded), mimetype=mime_type)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/settings', methods=['GET', 'POST'])
def settings_api():
    if request.method == 'GET':
        settings = load_settings()
        return jsonify(settings)
    else:
        data = request.json
        settings = load_settings()
        if "model" in data:
            settings["model"] = data["model"]
        if "deck" in data:
            settings["deck"] = data["deck"]
        save_settings(settings)
        return jsonify({"success": True, "model": settings.get("model"), "deck": settings.get("deck")})

def ask_llm_story(cards):
    words_text = "\n".join(
        [f"{i+1}. {c['front']} — {strip_html(c['back'])}" for i, c in enumerate(cards)]
    )

    prompt = f"""You are a creative English teacher. Write a short, coherent story in English that naturally incorporates ALL of the following words and phrases:

{words_text}

Rules:
1. Use each word or phrase at least once, naturally in context.
2. When a word or phrase first appears, wrap it in **bold** (e.g., **word**).
3. The story should be engaging and make sense as a whole.
4. Keep the story length reasonable (2-4 paragraphs).
5. Do not add any markdown formatting other than bold (**).
6. Return ONLY the story text, no preamble or explanation."""

    _, content = llm_chat(
        {
            "model": get_model(),
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.7,
            "max_tokens": 4096
        },
        timeout=300
    )

    if not content:
        raise Exception("LLM вернула пустой ответ (возможно, модель thinking и исчерпала лимит токенов)")
    return content


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/story')
def story():
    return render_template('story.html')


@app.route('/images')
def images():
    return render_template('images.html')


@app.route('/api/story_cards', methods=['POST'])
def story_cards_api():
    try:
        settings = load_settings()
        selected_deck = settings.get("deck", DECK)

        card_ids = anki("findCards", query=f'deck:"{selected_deck}" is:learn')

        if len(card_ids) < 3:
            lapse_ids = anki("findCards", query=f'deck:"{selected_deck}" prop:lapses>=1')
            card_ids = list(set(card_ids + lapse_ids))

        if len(card_ids) == 0:
            return jsonify({"error": "Нет карточек для повторения в этой колоде"}), 400

        note_ids = anki("cardsToNotes", cards=card_ids)
        note_ids = list(set(note_ids))

        notes = anki("notesInfo", notes=note_ids)

        cards = []
        for note in notes:
            front_raw = note["fields"]["Front"]["value"]
            back_raw = note["fields"]["Back"]["value"]
            cards.append({
                "id": note["noteId"],
                "front": strip_html(front_raw),
                "back": strip_html(back_raw),
                "front_preview": card_preview_html(front_raw, strip_tags=True),
                "back_preview": card_preview_html(back_raw, strip_tags=True)
            })

        random.shuffle(cards)
        cards = cards[:CARDS_TO_SELECT]

        return jsonify({"cards": cards, "total": len(cards)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/story_generate', methods=['POST'])
def story_generate_api():
    try:
        data = request.json
        cards = data.get('cards')

        if not cards or len(cards) == 0:
            return jsonify({"error": "Нет карточек для рассказа"}), 400

        story = ask_llm_story(cards)

        return jsonify({"story": story})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/select_cards', methods=['GET'])
def select_cards_api():
    try:
        settings = load_settings()
        selected_deck = settings.get("deck", DECK)
        note_ids = anki("findNotes", query=f'deck:"{selected_deck}"')
        if len(note_ids) < CARDS_TO_SELECT:
            return jsonify({"error": f"В колоде недостаточно карточек ({len(note_ids)})"}), 400
        
        selected_ids = random.sample(note_ids, CARDS_TO_SELECT)
        selected_notes = anki("notesInfo", notes=selected_ids)
        
        cards = []
        for note in selected_notes:
            front_raw = note["fields"]["Front"]["value"]
            back_raw = note["fields"]["Back"]["value"]
            
            cards.append({
                "id": note["noteId"],
                "front": strip_html(front_raw),
                "back": back_raw,
                "front_preview": card_preview_html(front_raw, strip_tags=True),
                "back_preview": card_preview_html(back_raw)
            })
        
        return jsonify({
            "cards": cards,
            "total_cards": len(note_ids)
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/select_worst', methods=['POST'])
def select_worst_api():
    try:
        data = request.json
        cards = data.get('cards')
        
        if not cards:
            return jsonify({"error": "Нет карточек для анализа"}), 400
        
        cards_info = [{"front": c["front"], "back": c["back"]} for c in cards]
        llm_res = ask_llm_worst_card(cards_info)

        try:
            worst_idx = int(llm_res.get("worst_index", 1)) - 1
        except (ValueError, TypeError):
            worst_idx = 0
        reason = llm_res.get("reason", "Не указана причина")
        
        worst_idx = max(0, min(worst_idx, len(cards)-1))
        
        worst_card = cards[worst_idx]
        good_cards = [c for i, c in enumerate(cards) if i != worst_idx]
        
        return jsonify({
            "worst_card": worst_card,
            "good_cards": good_cards,
            "worst_index": worst_idx,
            "llm_reason": reason
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/generate', methods=['POST'])
def generate_api():
    try:
        data = request.json
        front = data.get('front')
        good_cards = data.get('good_cards')
        
        examples = [(c["front"], c["back"]) for c in good_cards]
        new_back = ask_llm_generate(front, examples)
        
        return jsonify({"new_back": new_back})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/random_image_card', methods=['GET'])
def random_image_card_api():
    try:
        settings = load_settings()
        selected_deck = settings.get("deck", DECK)
        note_ids = anki("findNotes", query=f'deck:"{selected_deck}"')
        if not note_ids:
            return jsonify({"error": "В выбранной колоде нет карточек"}), 404

        # Keep notes grouped so every note with an image has the same chance
        # of being selected, regardless of how many images it contains.
        image_notes = []
        for start in range(0, len(note_ids), 500):
            notes = anki("notesInfo", notes=note_ids[start:start + 500]) or []
            for note in notes:
                images = []
                fields = note.get("fields", {})
                for field_name, field in fields.items():
                    raw = field.get("value", "") if isinstance(field, dict) else ""
                    for src in extract_image_sources(raw):
                        url = image_url(src)
                        if url:
                            images.append((field_name, raw, src, url))
                if images:
                    image_notes.append((note, images))

        if not image_notes:
            return jsonify({"error": "В этой колоде нет карточек с картинками"}), 404

        note, images = random.choice(image_notes)
        field_name, raw, src, url = random.choice(images)
        return jsonify({
            "card": {
                "id": note["noteId"],
                "field": field_name,
                "image_src": src,
                "image_url": url,
                "preview": card_preview_html(raw, highlight_src=src),
            },
            "total": len(image_notes)
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/update_image_card', methods=['POST'])
def update_image_card_api():
    try:
        data = request.json or {}
        target_id = data.get("note_id")
        field_name = data.get("field")
        old_src = data.get("old_src")
        filename = data.get("filename")
        encoded = data.get("data")

        if not all([target_id, field_name, old_src, filename, encoded]):
            return jsonify({"error": "Неполные данные для замены картинки"}), 400

        try:
            image_bytes, extension = decode_image_upload(filename, encoded)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

        notes = anki("notesInfo", notes=[target_id]) or []
        if not notes:
            return jsonify({"error": "Карточка не найдена в Anki"}), 404

        fields = notes[0].get("fields", {})
        if field_name not in fields:
            return jsonify({"error": "Поле карточки не найдено"}), 400
        raw = fields[field_name].get("value", "")
        if old_src not in extract_image_sources(raw):
            return jsonify({"error": "Исходная картинка уже изменена. Выберите другую карточку."}), 400

        # Use a server-generated name to avoid path traversal and collisions.
        media_filename = f"anki_random_{uuid.uuid4().hex}{extension}"
        anki(
            "storeMediaFile",
            filename=media_filename,
            data=base64.b64encode(image_bytes).decode("ascii")
        )
        new_raw = replace_image_source(raw, old_src, media_filename)
        if new_raw is None:
            raise Exception("Не удалось заменить картинку в HTML карточки")

        anki("updateNoteFields", note={
            "id": target_id,
            "fields": {field_name: new_raw}
        })

        return jsonify({
            "success": True,
            "filename": media_filename,
            "image_url": image_url(media_filename),
            "preview": card_preview_html(new_raw, highlight_src=media_filename)
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/update_card', methods=['POST'])
def update_card_api():
    try:
        data = request.json
        target_id = data.get('target_id')
        new_back = data.get('new_back')
        
        if not target_id or not new_back:
            return jsonify({"error": "Неполные данные"}), 400
        
        anki("updateNoteFields", note={
            "id": target_id,
            "fields": {"Back": new_back}
        })
        
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

if __name__ == '__main__':
    app.run(debug=True, port=5000)