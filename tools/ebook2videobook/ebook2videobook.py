import os, re, sys, json, glob, uuid, shutil, hashlib, argparse, subprocess, urllib.error, urllib.request
from difflib import SequenceMatcher
from html import escape
from pathlib import Path
from typing import Any, Callable, Optional
root_dir = str(Path(__file__).resolve().parents[2])
python_env_dir = os.path.join(root_dir, 'python_env')
python_env_exec = os.path.join(python_env_dir, 'Scripts', 'python.exe') if sys.platform == 'win32' else os.path.join(python_env_dir, 'bin', 'python')
# runs on e2a's python_env (torch, transformers, ebooklib): started by another interpreter, it starts again with python_env's
if os.path.isfile(python_env_exec) and os.path.normcase(os.path.realpath(sys.prefix)) != os.path.normcase(os.path.realpath(python_env_dir)) and not os.environ.get('E2A_EBOOK2VIDEOBOOK'):
    try:
        sys.exit(subprocess.run([python_env_exec, os.path.abspath(__file__), *sys.argv[1:]], env={**os.environ, 'E2A_EBOOK2VIDEOBOOK': '1'}).returncode)
    except KeyboardInterrupt:
        sys.exit(130)
examples = '''examples:
  ebook2videobook.py ebooks/book.epub --list_chapters
  ebook2videobook.py ebooks/book.epub --chapter 3
  ebook2videobook.py ebooks/livre.epub --chapter 2 --language fra --ollama_model qwen3.5:9b --device cuda
  ebook2videobook.py ebooks/book.epub --chapter 3 --stop_after speakers'''
description = '''Prototype: turn one chapter of an ebook into a videobook (mp4, soft subtitles).
A local LLM (Ollama) lists the characters and the places, tells who says each quoted text, cuts the chapter into
shots and writes their pictures. e2a speaks the chapter with one voice per character, a local image model draws one
picture per shot and ffmpeg puts them together with a slow zoom or pan.
Each step is saved as JSON in the work folder and done again only when what it is made from changed: correct a
speaker, a voice, a look or a prompt in "result", start the same command again and only what follows is redone.
Options this tool does not know (--speed, --temperature...) are given to e2a.'''
# image models: licenses that allow e2a's users to publish the result. references: the characters' portraits are given
# to the model with each prompt, so a face stays the same; without it only the written look does
image_models = {
    "flux2-klein": dict(repo='black-forest-labs/FLUX.2-klein-4B', pipeline='Flux2KleinPipeline', scheduler='', steps=4, guidance=1.0, width=1024, height=576, references=True, prompt_words=0),
    "dreamshaper-lcm": dict(repo='Lykon/dreamshaper-8-lcm', pipeline='StableDiffusionPipeline', scheduler='LCMScheduler', steps=8, guidance=2.0, width=768, height=432, references=False, prompt_words=50),
}
settings = dict(
    ollama_url='http://127.0.0.1:11434', ollama_ctx=8192, ollama_predict=3000, ollama_timeout=1800,
    chunk_words=700, chunk_quotes=24, context_paragraphs=3, prompt_batch=5,
    min_chapter_words=40, max_characters=2, fps=25, zoom=0.12, supersample=3,
    diffusers='diffusers==0.43.0', accelerate='accelerate==1.16.0',
)
narrator = 'narrator'
unknown = 'unknown'
span_types = ['dialogue', 'thought', 'narration']
emotions = ['neutral', 'happy', 'sad', 'angry', 'surprised', 'fear']
framings = ['wide shot', 'medium shot', 'close-up', 'over-the-shoulder shot', 'from behind', 'detail of an object']
# a still picture cannot speak: while a character talks, no framing where the lips are what one looks at
talking_framings = ['wide shot', 'medium shot', 'over-the-shoulder shot', 'from behind']
# opening mark -> closing marks. What closes a German quote opens an English one, so marks are read in order, never apart
quote_marks = {'“': '”', '„': '“”', '«': '»', '»': '«', '「': '」', '『': '』', '"': '"', '‘': '’'}
dash_marks = '—–―'
parser = argparse.ArgumentParser(prog='ebook2videobook.py', formatter_class=argparse.RawDescriptionHelpFormatter, epilog=examples, description=description, allow_abbrev=False)
parser.add_argument('ebook', help='Ebook file: epub, txt (one chapter), or any format calibre converts')
parser.add_argument('-c', '--chapter', type=int, default=1, help='Chapter number, as numbered by --list_chapters (default: 1)')
parser.add_argument('--list_chapters', action='store_true', help='Print the chapters and stop')
parser.add_argument('-l', '--language', default='eng', help='Language of the ebook, e2a ISO-639-3 code (default: eng)')
parser.add_argument('--voice', default='', help="Voice file of the narrator (default: the TTS engine's own)")
parser.add_argument('--tts_engine', default='', help="e2a TTS engine (default: e2a's own)")
parser.add_argument('--device', default='', help="Device of the TTS and image models, named as in e2a (default: e2a's own, the GPU when there is one for the pictures)")
parser.add_argument('--ollama_model', default='qwen3.5:4b', help='Ollama model, downloaded on first use (default: qwen3.5:4b)')
parser.add_argument('--ollama_url', default=os.environ.get('E2A_OLLAMA_URL', settings['ollama_url']), help=f"Ollama server (default: {settings['ollama_url']})")
parser.add_argument('--image_model', choices=['auto', *image_models], default='auto', help='Image model (default: auto, flux2-klein on a CUDA or ROCm GPU with 12 GB or more, else dreamshaper-lcm)')
parser.add_argument('--style', default='cinematic storybook illustration, soft natural light', help='Style of every picture, in English')
parser.add_argument('--min_shot', type=float, default=4.0, help='Shortest time a picture stays, in seconds (default: 4)')
parser.add_argument('--max_shot', type=float, default=20.0, help='Longest time a picture stays, in seconds, a longer sentence excepted (default: 20)')
parser.add_argument('--video_size', default='1280x720', help='Video size (default: 1280x720)')
parser.add_argument('--seed', type=int, default=1, help='Seed of the pictures (default: 1)')
parser.add_argument('--stop_after', choices=['speakers', 'shots'], default='', help='Stop once the speakers, or the shots and their prompts, are written, to correct them')
parser.add_argument('-o', '--output_dir', default='', help='Work folder, the video is written in it (default: audiobooks/videobooks/<ebook>_chapter<number>)')
args, e2a_args = parser.parse_known_args()
start_dir = os.getcwd()
fallbacks:list[str] = []
# names of any language on any console, and in order with what e2a and the image model print
sys.stdout.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)

def to_abs(path:str)->str:
    # from where the script was started, also once it runs from e2a's root
    return os.path.abspath(os.path.join(start_dir, os.path.expanduser(path)))

def stop(message:str)->None:
    print(f'Error: {message}')
    sys.exit(1)

def digest(data:Any)->str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()[:16]

def write_json(path:str, data:Any)->None:
    # written apart then renamed: a crash while writing never leaves half a file for the next start
    with open(f'{path}.tmp', 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(f'{path}.tmp', path)

def step(name:str, inputs:Any, run:Callable[[], Any])->Any:
    # "inputs" is what the step was made from: unchanged, its result is read back, the user's corrections included
    path = os.path.join(work_dir, f'{name}.json')
    key = digest(inputs)
    if os.path.isfile(path):
        try:
            with open(path, encoding='utf-8') as f:
                saved = json.load(f)
        except ValueError as e:
            stop(f'{path} is not valid JSON ({e}): correct it, or delete it to have it made again')
        if saved.get('inputs') == key:
            print(f'[{name}] already done, read from {path}')
            return saved['result']
    print(f'[{name}] …')
    result = run()
    if os.path.isfile(path):
        # corrections made on what no longer fits: kept beside
        os.replace(path, f'{path}.bak')
    write_json(path, {"inputs": key, "result": result})
    return result

def convert_to_epub(ebook:str)->str:
    epub = os.path.join(work_dir, 'source.epub')
    ebook_convert = shutil.which('ebook-convert')
    if not ebook_convert:
        stop('ebook-convert (calibre) not found: convert the ebook to epub first')
    os.makedirs(work_dir, exist_ok=True)
    if not os.path.isfile(epub) and subprocess.run([ebook_convert, ebook, epub], stdout=subprocess.DEVNULL).returncode != 0:
        stop(f'calibre cannot convert {ebook}')
    return epub

def read_epub(path:str)->list[dict]:
    import ebooklib
    from bs4 import BeautifulSoup, Comment
    from ebooklib import epub
    block_tags = ['p', 'div', 'li', 'blockquote', 'section', 'tr', 'br', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6']
    book = epub.read_epub(path, options={'ignore_ncx': True})
    docs = {item.id: item for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT)}
    chapters = []
    for item_id, _ in book.spine:
        if item_id not in docs:
            continue
        body = BeautifulSoup(docs[item_id].get_content(), 'html.parser').body
        if not body:
            continue
        # note markers: their number would be read in the middle of a sentence
        for tag in body.find_all(['script', 'style']) + [sup for sup in body.find_all('sup') if sup.find('a')]:
            tag.decompose()
        heading = body.find(['h1', 'h2', 'h3'])
        title = ' '.join(heading.get_text(' ').split()) if heading else ''
        for node in body.find_all(string=True):
            node.replace_with('' if isinstance(node, Comment) else re.sub(r'\s+', ' ', node))
        for tag in body.find_all(block_tags):
            tag.insert_before('\n')
            tag.insert_after('\n')
        paragraphs = [' '.join(line.split()) for line in body.get_text().split('\n') if line.strip()]
        if sum(len(paragraph.split()) for paragraph in paragraphs) >= settings['min_chapter_words']:
            chapters.append(dict(title=title or paragraphs[0][:60], paragraphs=paragraphs))
    return chapters

def read_chapters(ebook:str)->list[dict]:
    ext = os.path.splitext(ebook)[1].lower()
    if ext == '.txt':
        with open(ebook, encoding='utf-8-sig', errors='replace') as f:
            text = f.read()
        # a blank line ends a paragraph; without any, each line is one
        parts = re.split(r'\n\s*\n', text) if re.search(r'\n\s*\n', text.strip()) else text.split('\n')
        paragraphs = [' '.join(part.split()) for part in parts if part.strip()]
        return [dict(title=paragraphs[0][:60], paragraphs=paragraphs)] if paragraphs else []
    return read_epub(ebook if ext == '.epub' else convert_to_epub(ebook))

def split_dashes(paragraph:str)->list[tuple[str, bool]]:
    # a dialogue without quotes (French, Spanish, Russian...): the opening dash starts the speech, each next one, with a
    # space on one side, ends it or starts it again (—Hola —dijo Juan—. ¿Qué tal?)
    bounds = [0, *[m.start() for m in re.finditer(rf'(?<=\s)[{dash_marks}]|(?<=\S)[{dash_marks}](?=[\s.,;:!?…])', paragraph) if m.start()], len(paragraph)]
    return [(paragraph[a:b], not i % 2) for i, (a, b) in enumerate(zip(bounds, bounds[1:]))]

def split_quotes(paragraph:str)->list[tuple[str, bool]]:
    # (text, quoted) parts, marks included: joined, they are the paragraph again
    if re.match(rf'[{dash_marks}]|-\s', paragraph) and not re.search(r'[“„«"「]', paragraph):
        return split_dashes(paragraph)
    parts = []
    last = i = 0
    while i < len(paragraph):
        closers = quote_marks.get(paragraph[i])
        if not closers or (paragraph[i] == '‘' and i and paragraph[i - 1].isalnum()):
            i += 1
            continue
        end = next((j for j in range(i + 1, len(paragraph)) if paragraph[j] in closers and not (paragraph[j] == '’' and paragraph[j + 1:j + 2].isalnum())), None)
        if end is None:
            if paragraph[i] in '‘»':
                i += 1
                continue
            # no closing mark: a speech going on in the next paragraph
            end = len(paragraph) - 1
        if i > last:
            parts.append((paragraph[last:i], False))
        parts.append((paragraph[i:end + 1], True))
        last = i = end + 1
    if last < len(paragraph):
        parts.append((paragraph[last:], False))
    return parts

def split_spans(paragraphs:list[str])->list[dict]:
    spans = []
    for index, paragraph in enumerate(paragraphs):
        for text, quoted in split_quotes(paragraph):
            spans.append(dict(id=len(spans), paragraph=index, text=text, quoted=quoted and any(c.isalnum() for c in text)))
    return spans

def ollama_request(route:str, data:Optional[dict]=None, timeout:int=30)->Any:
    # no proxy: a system proxy cannot reach this machine's own Ollama
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    body = json.dumps(data).encode('utf-8') if data is not None else None
    request = urllib.request.Request(f"{args.ollama_url.rstrip('/')}{route}", data=body, headers={'Content-Type': 'application/json'})
    return opener.open(request, timeout=timeout)

def ollama_ready()->None:
    # called once per run, and only when a step needs the LLM
    if getattr(ollama_ready, 'done', False):
        return
    try:
        with ollama_request('/api/tags') as response:
            names = [model['name'] for model in json.load(response)['models']]
    except (OSError, ValueError) as e:
        stop(f'no Ollama server at {args.ollama_url} ({e}): install it from https://ollama.com and start it with "ollama serve"')
    if args.ollama_model not in names and f'{args.ollama_model}:latest' not in names:
        print(f'Downloading {args.ollama_model} with Ollama…')
        with ollama_request('/api/pull', {"model": args.ollama_model}, settings['ollama_timeout']) as response:
            for line in response:
                error = json.loads(line).get('error')
                if error:
                    stop(f'Ollama cannot download {args.ollama_model}: {error}')
    ollama_ready.done = True

def ollama_unload()->None:
    # the TTS and the image model need the memory: Ollama keeps a model loaded for 5 minutes on its own
    if getattr(ollama_ready, 'done', False):
        try:
            ollama_request('/api/generate', {"model": args.ollama_model, "keep_alive": 0}).close()
        except OSError:
            pass

def ask(label:str, prompt:str, schema:dict)->Optional[dict]:
    # the reply is held to the schema by Ollama: ids and names are picked from lists, the LLM cannot invent one. A reply
    # cut before its end is asked once more with another seed, then None: the caller goes on without it
    ollama_ready()
    data = {"model": args.ollama_model, "messages": [{"role": "user", "content": prompt}], "stream": False, "think": False, "format": schema,
        "options": {"temperature": 0.2, "num_ctx": settings['ollama_ctx'], "num_predict": settings['ollama_predict']}}
    error = ''
    for seed in (1, 2):
        data['options']['seed'] = seed
        try:
            with ollama_request('/api/chat', data, settings['ollama_timeout']) as response:
                reply = json.loads(json.load(response)['message']['content'])
            if all(key in reply for key in schema['required']):
                return reply
            error = 'incomplete reply'
        except urllib.error.HTTPError as e:
            stop(f"Ollama: {e.read().decode('utf-8', 'replace')[:300]}")
        except ValueError as e:
            error = f'invalid reply ({e})'
        except OSError as e:
            stop(f'Ollama: {e}')
        print(f'  {label}: {error}')
    fallbacks.append(label)
    return None

def schema_of(properties:dict)->dict:
    return {"type": "object", "properties": properties, "required": list(properties)}

def chunk_paragraphs(paragraphs:list[str], spans:list[dict])->list[list[int]]:
    quotes = [sum(1 for span in spans if span['paragraph'] == i and span['quoted']) for i in range(len(paragraphs))]
    chunks = [[]]
    words = count = 0
    for i, paragraph in enumerate(paragraphs):
        size = len(paragraph.split()) or 1
        if chunks[-1] and (words + size > settings['chunk_words'] or count + quotes[i] > settings['chunk_quotes']):
            chunks.append([])
            words = count = 0
        chunks[-1].append(i)
        words += size
        count += quotes[i]
    return chunks

def find_cast(paragraphs:list[str], chunks:list[list[int]])->dict:
    # lengths and counts have a limit: a small model can repeat itself until its reply is cut, and nothing of it is usable
    text = {"type": "string", "maxLength": 60}
    look = {"type": "string", "maxLength": 160}
    schema = schema_of({
        "characters": {"type": "array", "maxItems": 12, "items": schema_of({"name": text, "aliases": {"type": "array", "maxItems": 4, "items": text}, "gender": {"type": "string", "enum": ['female', 'male', unknown]}, "age": {"type": "string", "enum": ['child', 'adult', 'elder']}, "kind": {"type": "string", "maxLength": 30}, "look": look})},
        "first_person": text,
        "places": {"type": "array", "maxItems": 6, "items": schema_of({"name": text, "kind": {"type": "string", "maxLength": 30}, "look": look})},
    })
    cast = dict(characters=[], places=[], first_person='')
    for number, chunk in enumerate(chunks):
        known = f"\nAlready known, use the same names and do not list them again: {', '.join(item['name'] for item in cast['characters'] + cast['places'])}.\n" if cast['characters'] or cast['places'] else ''
        reply = ask(f'cast, part {number + 1}', f'''You prepare the illustrations and the voices of a book. Read this part of a chapter.
{known}
List:
- characters: every person or animal who speaks or acts, never a machine or an object. name: the name the text uses most. aliases: the other ways the text calls them ("the old man", "Mrs. Hill"). kind: in English, two or three words: "old man", "girl of ten", "black dog". look: in English, at most 15 words, what a painter needs: hair, build, clothes, not what is held. Keep what the text says, invent the rest to fit the period.
- first_person: the name of the character who tells the story as "I", or "" when the narrator is not in the story.
- places: where the scenes happen, the outside of a building apart from its inside. kind: in English, two or three words: "castle kitchen". look: in English, at most 15 words: period, light, main objects. No people.

Text:
{chr(10).join(paragraphs[i] for i in chunk)}''', schema)
        if reply is None:
            continue
        for key in ('characters', 'places'):
            names = {name.lower() for item in cast[key] for name in [item['name'], *item.get('aliases', [])]}
            for item in reply[key]:
                item['name'] = ' '.join(item['name'].split())
                # the narrator's own words are the "no character" choice further on
                if item['name'] and item['name'].lower() not in names | {narrator, unknown}:
                    names.add(item['name'].lower())
                    cast[key].append(item)
        cast['first_person'] = cast['first_person'] or next((item['name'] for item in cast['characters'] if item['name'].lower() == reply['first_person'].strip().lower()), '')
    # an alias two characters share (Mrs. Hill for the wife and her husband) names neither
    called = [alias.lower() for c in cast['characters'] for alias in {c['name'], *c['aliases']}]
    for character in cast['characters']:
        character['aliases'] = [alias for alias in dict.fromkeys(character['aliases']) if called.count(alias.lower()) == 1]
    return cast

def find_speakers(paragraphs:list[str], chunks:list[list[int]], spans:list[dict], cast:dict)->list[dict]:
    names = [character['name'] for character in cast['characters']]
    labels = {}
    people = '\n'.join(f"- {c['name']} ({c['gender']}, {c['age']}){'; also called ' + ', '.join(c['aliases']) if c['aliases'] else ''}" for c in cast['characters'])

    def _label_schema(text:str)->dict:
        # a title or a nickname is a few words and seldom ends a sentence: anything longer is said or thought by somebody
        speech = len(text.split()) >= 4 and re.search(r'[.,!?…]\W*$', text)
        return schema_of({"type": {"type": "string", "enum": span_types[:2] if speech else span_types}, "speaker": {"type": "string", "enum": [*names, unknown]}, "emotion": {"type": "string", "enum": emotions}})

    def _render(index:int, numbered:bool)->str:
        out = []
        for span in spans:
            if span['paragraph'] == index:
                label = labels.get(span['id'])
                if span['quoted'] and numbered:
                    out.append(f"[{span['id']}]{span['text']}[/{span['id']}]")
                elif label and label['type'] != 'narration':
                    out.append(f"({label['speaker']}:) {span['text']}")
                else:
                    out.append(span['text'])
        return ''.join(out)

    # called “the Beast”: a bare name between quotes is the narrator's, a call has its comma or its mark (“Clara!”)
    called = {name.lower() for c in cast['characters'] for name in [c['name'], *c['aliases']]}
    for number, chunk in enumerate(chunks):
        ids = [span['id'] for span in spans if span['quoted'] and span['paragraph'] in chunk and span['text'][1:-1].strip().lower() not in called]
        if not ids:
            continue
        before = '\n'.join(_render(i, False) for i in range(max(0, chunk[0] - settings['context_paragraphs']), chunk[0]))
        reply = ask(f'speakers, part {number + 1}', f'''In this part of a book each quoted text is numbered: [12]"text"[/12]. Tell who says each one.

Characters:
{people}
{'The one who says "I" outside the quotes is ' + cast['first_person'] + '.' if cast['first_person'] else ''}
For each number:
- type: "dialogue" when it is said aloud, "thought" when a character thinks it, "narration" when nobody says it (a title, a nickname, a word quoted by the narrator).
- speaker: who says or thinks it, the one named by the words around it (said, asked, replied...). Without such words, two characters who talk to each other take turns, one paragraph each; a character called by name in a quote is not the one who says it. "{unknown}" when nothing tells.
- emotion: the emotion of the voice.
{chr(10) + 'Just before, already done:' + chr(10) + before + chr(10) if before else ''}
Text:
{chr(10).join(_render(i, True) for i in chunk)}''', schema_of({str(i): _label_schema(spans[i]['text']) for i in ids}))
        for i in ids:
            labels[i] = reply[str(i)] if reply else dict(type='dialogue', speaker=unknown, emotion='neutral')
    result = []
    for span in spans:
        label = labels.get(span['id'], dict(type='narration', speaker=narrator, emotion='neutral'))
        speaker = label['speaker']
        if speaker not in names:
            # “My dear,” said his lady, “have you heard?”: a paragraph has one speaker, the rest of it tells who
            others = {labels[s['id']]['speaker'] for s in spans if s['paragraph'] == span['paragraph'] and s['id'] in labels and labels[s['id']]['type'] != 'narration'}
            others &= set(names)
            speaker = others.pop() if len(others) == 1 else narrator
        # nobody found: the narrator reads it, better than a wrong voice
        if label['type'] == 'narration':
            speaker = narrator
        result.append(dict(id=span['id'], paragraph=span['paragraph'], type=label['type'], speaker=speaker, emotion=label['emotion'], text=span['text']))
    return result

def pick_voices(cast:dict, spans:list[dict])->dict:
    # one of e2a's voices per speaking character, those who speak most first, of their age and gender in the book's
    # language, then English (cloned in the book's language by the TTS engine)
    voices_dir = os.path.join(root_dir, 'voices')
    used = {os.path.realpath(to_abs(args.voice))} if args.voice else set()
    lines = {c['name']: sum(len(span['text']) for span in spans if span['speaker'] == c['name']) for c in cast['characters']}
    voices = {}
    for character in sorted(cast['characters'], key=lambda c: -lines[c['name']]):
        if not lines[character['name']]:
            continue
        ages = [character['age'], *[age for age in ('adult', 'elder', 'child') if age != character['age']]]
        genders = [character['gender']] if character['gender'] != unknown else ['female', 'male']
        found = [path for language in dict.fromkeys((args.language, 'eng')) for age in ages for gender in genders
            for path in sorted(glob.glob(os.path.join(glob.escape(voices_dir), language, age, gender, '*.wav')))]
        free = next((path for path in found if os.path.realpath(path) not in used), None)
        voices[character['name']] = os.path.relpath(free, root_dir) if free else ''
        if free:
            used.add(os.path.realpath(free))
        else:
            print(f"  no voice left for {character['name']}: read by the narrator")
    return voices

def tag_text(spans:list[dict], voices:dict)->str:
    # html: e2a keeps its paragraphs, a txt file has a pause added at each blank line and its layout guessed by calibre
    paragraphs = {}
    for span in spans:
        text = escape(span['text'], quote=False)
        voice = voices.get(span['speaker'], '')
        if voice and any(c.isalnum() for c in text):
            path = to_abs(voice) if os.path.isabs(voice) else os.path.join(root_dir, voice)
            if not os.path.isfile(path):
                stop(f"voice of {span['speaker']} not found: {path}")
            if args.tts_engine.lower() in ('zonos2', 'zonos3') and span['emotion'] != 'neutral':
                text = f"[emotion:{span['emotion']}]{text}[/emotion]"
            text = f'[voice:{escape(path, quote=False)}]{text}[/voice]'
        paragraphs[span['paragraph']] = paragraphs.get(span['paragraph'], '') + text
    body = '\n'.join(f'<p>{text}</p>' for text in paragraphs.values())
    return f'<!DOCTYPE html>\n<html><head><meta charset="utf-8"><title>{escape(video_name)}</title></head><body>\n{body}\n</body></html>\n'

def make_audio(html:str)->dict:
    source = os.path.join(work_dir, f'{video_name}.html')
    with open(source, 'w', encoding='utf-8') as f:
        f.write(html)
    # a session named after what is spoken: an interrupted conversion goes on where it stopped, another text or voice
    # starts its own. e2a takes a --session only when its folder exists, and asks what to do with the audio found in it
    session_id = str(uuid.uuid5(uuid.NAMESPACE_URL, digest([html, work_dir, args.voice, args.tts_engine, e2a_args])))
    os.makedirs(os.path.join(root_dir, 'tmp', f'proc-{session_id}'), exist_ok=True)
    # a folder per session: nothing of another conversion in it, nothing to delete
    audio_dir = os.path.join(work_dir, 'audio', session_id[:8])
    os.makedirs(audio_dir, exist_ok=True)
    launcher = os.path.join(root_dir, 'ebook2audiobook.cmd' if sys.platform == 'win32' else 'ebook2audiobook.command')
    command = [launcher, '--headless', '--session', session_id, '--ebook', source, '--language', args.language, '--output_format', 'm4b', '--output_dir', audio_dir]
    for option, value in (('--voice', to_abs(args.voice) if args.voice else ''), ('--tts_engine', args.tts_engine), ('--device', args.device)):
        if value:
            command += [option, value]
    # its own python_env and run folder are set by the launcher, not taken from this script's
    env = {key: value for key, value in os.environ.items() if key not in ('VIRTUAL_ENV', 'E2A_EBOOK2VIDEOBOOK')}
    code = subprocess.run([*command, *e2a_args], cwd=root_dir, env=env, input='r\n', text=True).returncode
    audio = sorted(glob.glob(os.path.join(glob.escape(audio_dir), '**', '*.m4b'), recursive=True))
    if code != 0 or not audio or not os.path.isfile(os.path.splitext(audio[0])[0] + '.vtt'):
        stop(f'e2a made no audiobook with its subtitles in {audio_dir}')
    return dict(audio=os.path.relpath(audio[0], work_dir), vtt=os.path.relpath(os.path.splitext(audio[0])[0] + '.vtt', work_dir))

def parse_time(stamp:str)->float:
    seconds = 0.0
    for part in stamp.strip().replace(',', '.').split(':'):
        seconds = seconds * 60 + float(part)
    return seconds

def read_cues(path:str)->list[dict]:
    # e2a's sentences only: its "chapter N" cues mark the start of a block and repeat a text
    cues = []
    with open(path, encoding='utf-8-sig') as f:
        blocks = f.read().replace('\r\n', '\n').split('\n\n')
    for block in blocks:
        m = re.search(r'^block \d+ sentence \d+\n(\S+) --> (\S+)[^\n]*\n(.+)', block.strip(), flags=re.DOTALL | re.MULTILINE)
        if m:
            # e2a takes its tags out of the subtitles, and the space with them: "dark.[break][voice:…]Who" -> "dark.Who"
            text = re.sub(r'(?<=[^\W\d_]{2}[.!?…])(?=[^\W\d_])', ' ', ' '.join(m.group(3).split()))
            cues.append(dict(start=parse_time(m.group(1)), end=parse_time(m.group(2)), text=text))
    return cues

def media_duration(path:str)->float:
    result = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path], capture_output=True, text=True)
    return float(result.stdout.strip() or 0)

def add_cue_speakers(cues:list[dict], spans:list[dict])->None:
    # e2a rewrites the text it speaks (numbers in words, quotes, dashes) and cuts it its own way: the words of both texts
    # are matched to know who speaks in each cue
    word_pattern = re.compile(r'[\u3040-\u30ff\u3400-\u9fff]|[^\W_]+')
    source = [(word, span['speaker']) for span in spans for word in word_pattern.findall(span['text'].lower())]
    spoken = [(word, i) for i, cue in enumerate(cues) for word in word_pattern.findall(cue['text'].lower())]
    votes = [{} for _ in cues]
    for block in SequenceMatcher(None, [word for word, _ in source], [word for word, _ in spoken], autojunk=False).get_matching_blocks():
        for k in range(block.size):
            count = votes[spoken[block.b + k][1]]
            speaker = source[block.a + k][1]
            count[speaker] = count.get(speaker, 0) + 1
    for cue, count in zip(cues, votes):
        cue['speakers'] = [name for name, _ in sorted(count.items(), key=lambda item: -item[1]) if name != narrator]

def cut_shots(cues:list[dict], wanted:list[int], total:float)->list[int]:
    # first cue of each shot: the LLM's cuts, less those too close to the one before, plus some in the shots too long
    starts = [0]
    for i in sorted(set(wanted)):
        if i > 0 and cues[i]['start'] - cues[starts[-1]]['start'] >= args.min_shot and total - cues[i]['start'] >= args.min_shot:
            starts.append(i)
    result = []
    for first, following in zip(starts, [*starts[1:], len(cues)]):
        result.append(first)
        end = cues[following]['start'] if following < len(cues) else total
        while end - cues[result[-1]]['start'] > args.max_shot:
            begin = cues[result[-1]]['start']
            inside = [i for i in range(result[-1] + 1, following) if cues[i]['start'] - begin >= args.min_shot and end - cues[i]['start'] >= args.min_shot]
            if not inside:
                break
            # equal parts, not one of max_shot and what is left
            target = (end - begin) / -(-(end - begin) // args.max_shot)
            short_enough = [i for i in inside if cues[i]['start'] - begin <= args.max_shot] or inside[:1]
            result.append(min(short_enough, key=lambda i: abs(cues[i]['start'] - begin - target)))
    return result

def find_cuts(cues:list[dict])->list[int]:
    wanted = []
    size = settings['chunk_quotes'] * 2
    for first in range(0, len(cues), size):
        chunk = range(first, min(first + size, len(cues)))
        reply = ask(f'cuts, sentences {first}-{chunk[-1]}', f'''A chapter is read aloud over still pictures. For each numbered sentence, true when a new picture must appear with it: another place, a new action, an object or a character that becomes the center. false when the picture before still fits.

{chr(10).join(f"{i}. {', '.join(cues[i]['speakers']) + ': ' if cues[i]['speakers'] else ''}{cues[i]['text']}" for i in chunk)}''', schema_of({str(i): {"type": "boolean"} for i in chunk}))
        wanted += [i for i in chunk if reply and reply[str(i)]]
    return wanted

def find_shots(cues:list[dict], cast:dict, total:float)->list[dict]:
    names = [character['name'] for character in cast['characters']]
    places = [place['name'] for place in cast['places']]
    starts = cut_shots(cues, find_cuts(cues), total)
    shots = []
    for number, (first, following) in enumerate(zip(starts, [*starts[1:], len(cues)])):
        shots.append(dict(number=number, start=cues[first]['start'] if number else 0.0, end=cues[following]['start'] if following < len(cues) else total,
            text=' '.join(cue['text'] for cue in cues[first:following]), speakers=list(dict.fromkeys(name for cue in cues[first:following] for name in cue['speakers']))))
    people = '\n'.join(f"- {c['name']}: {look_of(c)}" for c in cast['characters'])
    where = '\n'.join(f"- {p['name']}: {look_of(p)}" for p in cast['places'])
    for first in range(0, len(shots), settings['prompt_batch']):
        batch = shots[first:first + settings['prompt_batch']]
        properties = {}
        for shot in batch:
            properties[str(shot['number'])] = schema_of({
                "place": {"type": "string", "enum": places or [unknown]},
                "characters": {"type": "array", "items": {"type": "string", "enum": names or [unknown]}, "maxItems": settings['max_characters']},
                "framing": {"type": "string", "enum": talking_framings if shot['speakers'] else framings},
                "action": {"type": "string", "maxLength": 240},
            })
        before = shots[first - 1] if first else None
        reply = ask(f"pictures {batch[0]['number']}-{batch[-1]['number']}", f'''You choose the picture shown while each part of a chapter is read.

Characters:
{people}

Places:
{where}
{'The one who says "I" is ' + cast['first_person'] + '.' if cast['first_person'] else ''}
{'The picture before: ' + before['action'] + ' (' + before['place'] + ')' if before else ''}
For each numbered part:
- place: where it happens.
- characters: only those seen in the picture, at most {settings['max_characters']}, none for a landscape or an object.
- framing: how it is seen. Not the same one each time.
- action: in English, one sentence of at most 25 words: what the eye sees at that moment, posture, gesture, objects, light. Call the characters by their name. Nothing that cannot be painted: no speech, no sound, no thought, no written text.

{chr(10).join(f"[{shot['number']}] {'(' + ', '.join(shot['speakers']) + ' speaking) ' if shot['speakers'] else ''}{shot['text']}" for shot in batch)}''', schema_of(properties))
        for shot in batch:
            seen = [name for name in dict.fromkeys(shot['speakers']) if name in names]
            picture = reply[str(shot['number'])] if reply else dict(place=before['place'] if before else (places or [unknown])[0], characters=seen, framing='medium shot', action=shot['text'][:160])
            shot.update(place=picture['place'], characters=list(dict.fromkeys(name for name in picture['characters'] if name in names))[:settings['max_characters']], framing=picture['framing'], action=picture['action'].strip())
    return shots

def look_of(item:dict)->str:
    return ', '.join(part for part in (item['kind'].strip(' .'), item['look'].strip(' .')) if part)

def picture_prompt(shot:dict, cast:dict, model:dict)->str:
    # the looks are written in by this script, the same words in each picture: left to the LLM, they change every time.
    # They take the place of the names: an image model does not know who Thomas is, and paints the name as a signature
    words_of = {c['name']: set(re.findall(r'\w{3,}', c['name'])) for c in cast['characters']}
    action = shot['action'].strip(' .')
    framing = shot['framing']
    if len(shot['characters']) < 2:
        # nobody to speak to, nor a shoulder to look over: the image model paints a listener, the double of the character
        action = re.sub(r"""(?ix) (?:^|,?\s+) (?:as|while|when) \s+ (?:(?:(?:mrs?|ms|dr)\.|[\w'’]+)\s+){1,3}?
            (?:speak|talk|say|tell|ask|shout|whisper|call)(?:s|ing)?\b [^,.;]*""", '', action).strip(' ,')
        framing = 'medium shot' if framing == 'over-the-shoulder shot' else framing
    rest = []
    for character in cast['characters']:
        name = character['name']
        # written "Thomas" for Thomas Hale as well, but not "Bennet" when Mr. and Mrs. Bennet are both in the book. Said
        # twice, once in the action and once after it, a character is drawn twice
        own_words = words_of[name] - set().union(*(words for other, words in words_of.items() if other != name))
        called = sorted({name, *character['aliases'], *own_words}, key=len, reverse=True)
        short = f"the {character['kind'].strip(' .')}"
        described = f"{short} ({character['look'].strip(' .')})" if name in shot['characters'] else short
        pattern = rf"(?<!\w)(?:{'|'.join(map(re.escape, called))})(?!\w)"
        action, found = re.subn(pattern, lambda m: described, action, count=1)
        if found:
            head, tail = action.split(described, 1)
            action = head + described + re.sub(pattern, lambda m: short, tail)
        elif name in shot['characters']:
            rest.append(f'In the picture: {described}')
    place = next((look_of(p) for p in cast['places'] if p['name'] == shot['place']), '')
    parts = [args.style, framing, action, *rest, place, 'mouth closed' if shot['speakers'] and shot['characters'] else '']
    words = '. '.join(part for part in parts if part).split()
    return ' '.join(words[:model['prompt_words']] if model['prompt_words'] else words)

def install_diffusers()->str:
    # in a folder of its own beside python_env's packages, without their dependencies: torch, transformers and the rest
    # are python_env's, already the right ones for this device, and none of them may change for the TTS engines
    packages_dir = os.path.join(python_env_dir, 'videobook')
    marker = os.path.join(packages_dir, '.installed')
    wanted = f"{settings['diffusers']} {settings['accelerate']}"
    if os.path.isfile(marker):
        with open(marker, encoding='utf-8') as f:
            if f.read() == wanted:
                return packages_dir
    uv = shutil.which('uv') or os.path.join(os.path.expanduser('~'), '.local', 'bin', 'uv')
    shutil.rmtree(packages_dir, ignore_errors=True)
    if subprocess.run([uv, 'pip', 'install', '--quiet', '--python', sys.executable, '--target', packages_dir, '--no-deps', *wanted.split()]).returncode != 0:
        stop(f'cannot install {wanted}')
    with open(marker, 'w', encoding='utf-8') as f:
        f.write(wanted)
    return packages_dir

def draw(jobs:list[dict], model:dict)->None:
    jobs_file = os.path.join(work_dir, 'image_jobs.json')
    write_json(jobs_file, {"model": model, "device": args.device, "cache_dir": os.path.join(root_dir, 'models', 'image'), "jobs": jobs})
    env = {**os.environ, 'PYTHONPATH': install_diffusers(), 'PYTHONUTF8': '1'}
    if subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'image_worker.py'), jobs_file], env=env).returncode != 0:
        print('  the image model stopped before its end')

def choose_image_model()->str:
    if args.image_model != 'auto':
        return args.image_model
    import torch
    enough = args.device.lower() != 'cpu' and torch.cuda.is_available() and torch.cuda.get_device_properties(0).total_memory >= 12 * 1000 ** 3
    return 'flux2-klein' if enough else 'dreamshaper-lcm'

def make_pictures(shots:list[dict], cast:dict)->list[str]:
    # each file is named after all that made it: a prompt corrected in shots.json gets a new picture, the others stay
    name = choose_image_model()
    model = image_models[name]
    images_dir = os.path.join(work_dir, 'images')
    os.makedirs(images_dir, exist_ok=True)
    jobs = []
    portraits = {}
    if model['references']:
        for character in cast['characters']:
            if any(character['name'] in shot['characters'] for shot in shots):
                prompt = f"{args.style}. Portrait of the {look_of(character)}, waist up, facing the viewer, mouth closed, plain neutral background"
                portraits[character['name']] = os.path.join(images_dir, f'portrait_{digest([name, prompt, args.seed])}.png')
                jobs.append(dict(file=portraits[character['name']], prompt=prompt, seed=args.seed, references=[]))
    files = []
    for shot in shots:
        prompt = picture_prompt(shot, cast, model)
        references = [portraits[character] for character in shot['characters'] if character in portraits]
        seed = args.seed + shot['number']
        files.append(os.path.join(images_dir, f"{shot['number']:04d}_{digest([name, prompt, seed, [os.path.basename(path) for path in references]])}.png"))
        jobs.append(dict(file=files[-1], prompt=prompt, seed=seed, references=references))
    missing = [job for job in jobs if not os.path.isfile(job['file'])]
    print(f"[pictures] {len(jobs) - len(missing)} of {len(jobs)} already done, {name}")
    if missing:
        draw(missing, model)
    done = [file for file in files if os.path.isfile(file)]
    if not done:
        stop('no picture was made')
    # a picture that failed leaves the one before on screen (the first one that exists at the very start)
    shown = []
    for number, file in enumerate(files):
        if not os.path.isfile(file):
            fallbacks.append(f'picture {number}')
            file = shown[-1] if shown else done[0]
        shown.append(file)
    return shown

def write_srt(cues:list[dict], path:str)->None:
    def _stamp(seconds:float)->str:
        ms = round(seconds * 1000)
        return f'{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}'

    with open(path, 'w', encoding='utf-8') as f:
        for i, cue in enumerate(cues):
            f.write(f"{i + 1}\n{_stamp(cue['start'])} --> {_stamp(cue['end'])}\n{cue['text']}\n\n")

def make_video(shots:list[dict], images:list[str], cues:list[dict], audio:str)->str:
    width, height = map(int, args.video_size.lower().split('x'))
    fps = settings['fps']
    clips_dir = os.path.join(work_dir, 'clips')
    os.makedirs(clips_dir, exist_ok=True)
    clips = []
    for shot, image in zip(shots, images):
        # frames from the shot's place in the chapter, not from its length: rounding never adds up to a delay
        frames = max(1, round(shot['end'] * fps) - round(shot['start'] * fps))
        zoom = settings['zoom']
        progress = f'on/{frames}'
        center = dict(x='(iw-iw/zoom)/2', y='(ih-ih/zoom)/2')
        motion = [
            dict(center, z=f'1+{zoom}*{progress}'),
            dict(center, z=f'1+{zoom}', x=f'(iw-iw/zoom)*{progress}'),
            dict(center, z=f'1+{zoom}*(1-{progress})'),
            dict(center, z=f'1+{zoom}', x=f'(iw-iw/zoom)*(1-{progress})'),
        ][shot['number'] % 4]
        clip = os.path.join(clips_dir, f"{shot['number']:04d}_{digest([os.path.basename(image), frames, motion, width, height, fps, settings['supersample']])}.mp4")
        clips.append(clip)
        if os.path.isfile(clip):
            continue
        # zoompan moves by whole pixels of its input: enlarged first, the slow motion does not shake
        w, h = width * settings['supersample'], height * settings['supersample']
        video_filter = f"scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,crop={w}:{h},zoompan=z='{motion['z']}':x='{motion['x']}':y='{motion['y']}':d={frames}:s={width}x{height}:fps={fps},format=yuv420p"
        command = ['ffmpeg', '-loglevel', 'error', '-nostdin', '-y', '-i', image, '-vf', video_filter, '-frames:v', str(frames), '-c:v', 'libx264', '-preset', 'medium', '-crf', '19', f'{clip}.tmp.mp4']
        if subprocess.run(command).returncode != 0:
            stop(f"ffmpeg cannot make the clip of shot {shot['number']}")
        os.replace(f'{clip}.tmp.mp4', clip)
        print(f"  clip {shot['number'] + 1}/{len(shots)}")
    clips_file = os.path.join(clips_dir, 'clips.txt')
    with open(clips_file, 'w', encoding='utf-8') as f:
        f.write(''.join(f"file '{os.path.basename(clip)}'\n" for clip in clips))
    subtitles = os.path.join(work_dir, 'subtitles.srt')
    write_srt(cues, subtitles)
    video = os.path.join(work_dir, f'{video_name}.mp4')
    command = ['ffmpeg', '-loglevel', 'error', '-nostdin', '-y', '-f', 'concat', '-safe', '0', '-i', clips_file, '-i', audio, '-i', subtitles,
        '-map', '0:v', '-map', '1:a:0', '-map', '2:s', '-map_chapters', '-1', '-c:v', 'copy', '-c:a', 'copy', '-c:s', 'mov_text',
        '-metadata:s:a:0', f'language={args.language}', '-metadata:s:s:0', f'language={args.language}', '-movflags', '+faststart', video]
    if subprocess.run(command).returncode != 0:
        stop('ffmpeg cannot put the video together')
    return video

def main()->None:
    spans = split_spans(chapter['paragraphs'])
    chunks = chunk_paragraphs(chapter['paragraphs'], spans)
    cast = step('characters', [chapter, args.ollama_model], lambda: find_cast(chapter['paragraphs'], chunks))
    # the looks draw the pictures only: a look corrected leaves the speakers, the audio and the shots as they are
    people = [{key: value for key, value in c.items() if key not in ('kind', 'look')} for c in cast['characters']]
    speakers = step('speakers', [chapter, people, cast['first_person'], args.ollama_model], lambda: find_speakers(chapter['paragraphs'], chunks, spans, cast))
    voices = step('voices', [people, [[span['speaker'], len(span['text'])] for span in speakers], args.language, args.voice], lambda: pick_voices(cast, speakers))
    quoted = [span for span in speakers if span['type'] != 'narration']
    for name in [narrator, *voices]:
        print(f"  {name}: {sum(1 for span in quoted if span['speaker'] == name)} quotes, voice {voices.get(name) or args.voice or 'default'}")
    ollama_unload()
    if args.stop_after == 'speakers':
        print(f'Correct characters.json, speakers.json or voices.json in {work_dir}, then start again without --stop_after')
        return
    html = tag_text(speakers, voices)
    sound = step('audio', [html, args.tts_engine, args.voice, e2a_args], lambda: make_audio(html))
    audio = os.path.join(work_dir, sound['audio'])
    if not os.path.isfile(audio):
        stop(f'{audio} is gone: delete audio.json to have it made again')
    cues = read_cues(os.path.join(work_dir, sound['vtt']))
    if not cues:
        stop('no sentence in the subtitles of the audiobook')
    add_cue_speakers(cues, speakers)
    total = max(media_duration(audio), cues[-1]['end'])
    shots = step('shots', [cues, people, [place['name'] for place in cast['places']], cast['first_person'], args.min_shot, args.max_shot, args.ollama_model], lambda: find_shots(cues, cast, total))
    ollama_unload()
    print(f'  {len(cues)} sentences, {len(shots)} shots, {total:.0f} seconds')
    if args.stop_after == 'shots':
        print(f'Correct shots.json or the looks of characters.json in {work_dir}, then start again without --stop_after')
        return
    images = make_pictures(shots, cast)
    print('[video] …')
    video = make_video(shots, images, cues, audio)
    if fallbacks:
        print(f"Done without the model's answer, worth a look: {', '.join(fallbacks)}")
    print(f'Videobook: {video}')

os.chdir(root_dir)
ebook = to_abs(args.ebook)
if not os.path.isfile(ebook):
    stop(f'{ebook} not found')
if not re.fullmatch(r'\d+x\d+', args.video_size.lower()) or any(int(n) % 2 for n in args.video_size.lower().split('x')):
    stop('--video_size must be two even numbers, i.e. 1280x720')
safe_name = re.sub(r'[^\w-]+', '_', Path(ebook).stem).strip('_')
video_name = f'{safe_name}_chapter{args.chapter}'
work_dir = to_abs(args.output_dir) if args.output_dir else os.path.join(root_dir, 'audiobooks', 'videobooks', video_name)
chapters = read_chapters(ebook)
if args.list_chapters:
    for number, item in enumerate(chapters):
        print(f"{number + 1:4d}  {sum(len(p.split()) for p in item['paragraphs']):6d} words  {item['title']}")
    sys.exit(0)
if not 1 <= args.chapter <= len(chapters):
    stop(f'chapter {args.chapter} not found, the ebook has {len(chapters)}: see --list_chapters')
chapter = chapters[args.chapter - 1]
os.makedirs(work_dir, exist_ok=True)
try:
    main()
except KeyboardInterrupt:
    print('Stopped, the same command goes on from here')
    sys.exit(130)
