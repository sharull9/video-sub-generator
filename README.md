# Subtitle Workbench

Generate timed SubRip subtitles from local video or audio. Whisper runs locally and can use a GPU. Optional OCR reads burned-in text for context, and Claude Code, Codex, OpenCode, or a custom CLI can translate the transcript. The dashboard tracks progress, keeps checkpoints, and lets you review wording against frames from the scene.

## Install on Windows

Run the Windows x64 setup executable and open **Subtitle Workbench** from the Start menu. Jobs, cue review, and exports open in the native desktop window. The installer includes Qt, the Python runtime, FFmpeg, the Vulkan build of whisper.cpp, and OCR dependencies. On first run, choose **Download model** for the Whisper model, or **Use existing file** to import an official large-v3-turbo model. Translation CLIs are installed and signed in separately. The installed app stores jobs, configuration, and the model under `%LOCALAPPDATA%\SubtitleWorkbench\data`.

## Run from source

1. Install Python 3.11 or newer and [FFmpeg](https://ffmpeg.org/download.html). Put both `ffmpeg` and `ffprobe` on PATH.
2. Install or build [whisper.cpp](https://github.com/ggml-org/whisper.cpp) and download a multilingual model such as [Whisper large-v3-turbo](https://huggingface.co/ggerganov/whisper.cpp/blob/main/ggml-large-v3-turbo.bin). For an AMD GPU, build whisper.cpp with `-DGGML_VULKAN=ON`. Place the executable and any accompanying libraries under `.runtime/whisper/` and the model at `.runtime/models/ggml-large-v3-turbo.bin`, or set their paths in `.workbench/config.json` using the example below.
3. For burned-in subtitle OCR, create a virtual environment with `python -m venv .venv` and install `requirements-ocr.txt` using that environment's Python. If you plan to translate, install and sign in to your preferred CLI.

Install the dashboard dependencies with `python -m pip install -r requirements.txt` before starting from source.

## Run a job

Open [Start Subtitle Workbench.cmd](Start%20Subtitle%20Workbench.cmd) on Windows to launch the desktop dashboard. Closing the app pauses active jobs. To run the dashboard in a browser from source, run `python app.py` and open `http://127.0.0.1:8765`. Keep the Python process running while jobs are active.

1. Choose a local video or audio file. Use Auto-detect or select the language spoken in the audio. FFmpeg reads the default audio track.
2. Choose a target language and a translation CLI, or select Transcription only. Claude Code, Codex, OpenCode, and a configurable custom command are supported. Sign in to the chosen CLI before starting a job. In the desktop app, choose a model from **Names and CLI settings**, enter a model ID, or leave **CLI default** to use the CLI’s configuration.
3. Add names under **Names and CLI settings**. A nearby `names.json` is loaded automatically. A glossary entry preserves the spelling when the word is used as a name. The translation request also includes neighboring cues so the CLI can distinguish names from common words.
4. Enable **Read burned-in subtitles** to scan for light text near the bottom of the video. This supplies translation context and, when the languages match, a timing comparison. Tracks are timed to the audio. OCR quality varies with font, position, and contrast.
5. Start the job. The first SRT is available as soon as Whisper finishes. Download the translated SRT when the remaining batches finish.

## Review wording in the scene

Open **Review a cue** and enter its SRT cue number. The dashboard shows frames just before, during, and after the line, with the source text and its neighbors. Edit the translation and save it once the job finishes. This updates the translated SRT with the original cue timing. The frames stay local.

For a recurring wording preference, enter it under **Names and CLI settings → Translation notes** before starting a job. For example, “Use *breastfeed* when Turkish *emzirmek* refers to feeding a baby.” The translator receives these notes with each batch.

## Restart or switch providers

The worker has one queue. It checkpoints completed Whisper windows and validated translation batches. **Pause job** stops the current process. **Resume job** keeps completed work. A paused or failed job can resume with a different CLI and model. Selecting a fallback permits the app to send an unfinished batch to that CLI if the primary CLI cannot finish it.

The worker validates each returned cue ID and subtitle. It sends one correction request for malformed translations. Review name flags and the timing comparison in the report. If a separate AI assistant is investigating a failed job, give it the job ID and use the commands below. A failed or interrupted CLI request may still have consumed quota even when counters were unavailable.

## Tools and settings

- Python 3.11+, `ffmpeg` and `ffprobe` on PATH.
- `whisper-cli` and a multilingual whisper.cpp model. Download or build these separately using the setup steps above. Uncheck **Use GPU for Whisper** for CPU execution.
- Optional OCR uses `rapidocr`, `numpy`, `opencv-python-headless`, and `onnxruntime`. The launcher uses the local `.venv` when present. To set up OCR elsewhere, install the dependencies with `pip install -r requirements-ocr.txt`.

The data directory defaults to `.workbench` next to `app.py`. Set `SUBTITLE_WORKBENCH_DATA` or pass `--data` to keep jobs elsewhere. Add `config.json` to that directory to override the executable, model, or custom provider.

```json
{
  "whisper": "C:/tools/whisper/bin/whisper-cli.exe",
  "whisper_model": "C:/models/ggml-large-v3-turbo.bin",
  "custom_command": ["C:/Python313/python.exe", "C:/tools/translate_adapter.py"]
}
```

A custom command receives the prompt on stdin and writes the JSON subtitle array to stdout. Supply the executable and arguments as individual array entries. The command runs in a per-job working directory. Use absolute paths to scripts and settings. The built-in CLIs may send prompt text to their remote model service. Media decoding and transcription run locally.

## Monitor from a terminal

```powershell
python monitor.py tools
python monitor.py list
python monitor.py watch JOB_ID
python monitor.py report JOB_ID
python monitor.py usage
python monitor.py pause JOB_ID
python monitor.py resume JOB_ID --provider codex
```

Replace `JOB_ID` with an ID from the list. `watch` emits status changes until the job completes, pauses, or fails. Reports contain recorded attempts, wall time, available token and cache counters, reported cost, and quota data when the CLI returns it. Missing counters stay blank. CLI-reported cost estimates may differ from billing.

## Build the Windows installer

Install [Inno Setup 6](https://jrsoftware.org/isinfo.php), a Vulkan-enabled Windows x64 build of whisper.cpp, and Windows x64 FFmpeg. Create the virtual environment, then run:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-ocr.txt -r windows\requirements-build.txt
.\windows\build.ps1 -WhisperLicense C:/src/whisper.cpp/LICENSE
```

The build uses the Whisper binaries in `.runtime/whisper` and FFmpeg on PATH. Run `Get-Help .\windows\build.ps1 -Parameter *` to see the overrides for tool paths and license files. The installer and its SHA-256 checksum appear in `dist/installer`. The build includes license files from the specified Whisper and FFmpeg installations.
