"""Offline machine translation for draft subtitles.

Uses the Argos Translate model packages (OPUS-MT weights converted for CTranslate2) without the
argostranslate package itself, which would pull in PyTorch through stanza. Subtitle cues are already
short, so they go straight to the translator without sentence splitting.
"""

import json
import shutil
import threading
import urllib.request
import zipfile
from pathlib import Path

INDEX_URL = "https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json"
PIVOT = "en"
HEADERS = {"User-Agent": "SubtitleWorkbench/0.1"}


def fetch(url, timeout):
    return urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=timeout)


class Unavailable(RuntimeError):
    """Local translation cannot run: missing packages, or no model for this language pair."""


def runtime_ready():
    try:
        import ctranslate2  # noqa: F401
        import sentencepiece  # noqa: F401
    except ImportError:
        return False
    return True


class LocalTranslator:
    def __init__(self, root):
        self.root = Path(root) / "translation-models"
        self.lock = threading.Lock()
        self.loaded = {}

    # Models --------------------------------------------------------------

    def _index(self):
        cache = self.root / "index.json"
        try:
            with fetch(INDEX_URL, 30) as response:
                data = response.read()
            self.root.mkdir(parents=True, exist_ok=True)
            cache.write_bytes(data)
        except OSError:
            if not cache.is_file():
                raise Unavailable("Could not reach the offline translation model index. Check the internet connection.") from None
            data = cache.read_bytes()
        return json.loads(data)

    def _installed(self, source, target):
        folder = self.root / f"{source}_{target}"
        return folder if (folder / "model" / "model.bin").is_file() else None

    def route(self, source, target):
        """Language pairs to chain: direct, or through English."""
        source, target = source.split("-")[0], target.split("-")[0]
        if source == target:
            raise Unavailable("Source and target are the same language.")
        if source == "auto":
            raise Unavailable("Choose the spoken language to use offline drafts; auto-detect is not supported.")
        installed = lambda pair: self._installed(*pair)  # noqa: E731
        if installed((source, target)):
            return [(source, target)]
        if source != PIVOT and target != PIVOT and installed((source, PIVOT)) and installed((PIVOT, target)):
            return [(source, PIVOT), (PIVOT, target)]
        pairs = {(item["from_code"], item["to_code"]) for item in self._index()}
        if (source, target) in pairs:
            return [(source, target)]
        if (source, PIVOT) in pairs and (PIVOT, target) in pairs:
            return [(source, PIVOT), (PIVOT, target)]
        raise Unavailable(f"No offline model translates {source} to {target}. Use AI for every line instead.")

    def ensure(self, source, target, progress=None, cancel=None):
        """Download any missing model for the pair. Returns the route."""
        route = self.route(source, target)
        for pair in route:
            if self._installed(*pair):
                continue
            package = next((item for item in self._index() if (item["from_code"], item["to_code"]) == pair), None)
            if package is None:
                raise Unavailable(f"No offline model for {pair[0]} to {pair[1]}.")
            errors = []
            for url in package["links"]:
                try:
                    self._download(pair, url, progress, cancel)
                    break
                except (OSError, zipfile.BadZipFile) as exc:
                    errors.append(f"{url}: {exc}")
            else:
                raise Unavailable(f"Could not download the {pair[0]}→{pair[1]} model. " + "; ".join(errors))
        return route

    def _download(self, pair, url, progress, cancel):
        self.root.mkdir(parents=True, exist_ok=True)
        partial = self.root / f"{pair[0]}_{pair[1]}.download"
        with fetch(url, 60) as response, partial.open("wb") as handle:
            total = int(response.headers.get("Content-Length") or 0)
            received = 0
            while chunk := response.read(1 << 20):
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("Download cancelled")
                handle.write(chunk)
                received += len(chunk)
                if progress:
                    progress(received, total, f"{pair[0]}→{pair[1]}")
        staging = self.root / f"{pair[0]}_{pair[1]}.staging"
        shutil.rmtree(staging, ignore_errors=True)
        with zipfile.ZipFile(partial) as archive:
            archive.extractall(staging)
        inner = next(path for path in staging.iterdir() if path.is_dir())
        destination = self.root / f"{pair[0]}_{pair[1]}"
        shutil.rmtree(destination, ignore_errors=True)
        inner.rename(destination)
        shutil.rmtree(staging, ignore_errors=True)
        partial.unlink(missing_ok=True)

    # Translation ---------------------------------------------------------

    def _engine(self, pair):
        with self.lock:
            if pair not in self.loaded:
                import ctranslate2
                import sentencepiece

                folder = self._installed(*pair)
                if folder is None:
                    raise Unavailable(f"The {pair[0]}→{pair[1]} model is not installed.")
                self.loaded[pair] = (
                    ctranslate2.Translator(str(folder / "model"), device="cpu", inter_threads=1, intra_threads=4),
                    sentencepiece.SentencePieceProcessor(model_file=str(folder / "sentencepiece.model")),
                )
            return self.loaded[pair]

    def translate(self, lines, source, target):
        if not runtime_ready():
            raise Unavailable("Offline translation needs the ctranslate2 and sentencepiece packages.")
        texts = list(lines)
        for pair in self.route(source, target):
            translator, pieces = self._engine(pair)
            results = translator.translate_batch(
                [pieces.encode(text, out_type=str) for text in texts], beam_size=3, max_batch_size=48,
            )
            texts = [pieces.decode(result.hypotheses[0]) for result in results]
        return texts
