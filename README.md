# clipspeak

Clean whatever is on the clipboard (articles, PDFs, chat, Markdown) and read it aloud through an
OpenAI-compatible TTS server. Built for [Kokoro-FastAPI](https://github.com/remsky/Kokoro-FastAPI),
works with anything that serves `POST /v1/audio/speech` with `response_format: "pcm"`.

Bound to a hotkey: press once to read the clipboard, press again to stop.

## Speed

- Audio is requested as raw 24 kHz PCM with `stream: true` and piped straight into `pw-cat`,
  so there is no decoder or container in the way.
- **Fast start:** the server batches about 175 tokens before sending its first audio. clipspeak
  sends the first sentence as its own request, so speech starts after that one sentence (around
  150 ms on a GPU server versus around 300 ms for a full first chunk). The rest is requested
  straight after and is ready long before the first sentence finishes playing.
- A reader thread pulls the whole response as fast as the server sends it while a writer thread
  feeds the player. The HTTP connection stays short even for a 20-minute article or a pause.

## Use

```
clipspeak                       # read the clipboard (stops anything already playing)
clipspeak --toggle              # same, but stop instead if already playing (for the hotkey)
clipspeak -p                    # read the highlighted text (primary selection); does nothing if none
clipspeak -v bm_george -s 1.2   # another voice, faster
clipspeak -t "some text"        # read text given on the command line
clipspeak -f article.txt        # read a file; -f - reads stdin
clipspeak --save out.wav        # write a WAV file instead of playing
clipspeak clean                 # print the cleaned clipboard text, do not speak
clipspeak pause | stop | status
clipspeak voices [filter]       # list server voices and your aliases
clipspeak key set               # store an API key (prompted, hidden); key clear / key status
clipspeak --timing              # print latency figures to stderr
```

Run `clipspeak speak --help` for every option.

## Cleaning

The tool works through the text in this order:

- Repairs broken Unicode: garbled quotes like `â€™`, ligatures like `ﬁ`, zero-width characters,
  non-breaking spaces and curly quotes. Uses `python-ftfy` when it is installed.
- Removes footnote marks such as `[1]`, `[citation needed]` and `²`.
- Strips Markdown and stray HTML. Table rows are read as lists.
- Drops URLs by default; `--urls domain` reads "link to example.com" instead.
- Drops common page clutter: share buttons, "Advertisement", "5 min read", photo credits,
  bylines, cookie banners, "Related articles", and lines that are only symbols or numbers.
- Rejoins hard-wrapped lines and words split across a line with a hyphen (`exam-`/`ple`).
- Ends headings and list items with a full stop so they get a pause.
- Reads number ranges like `250–300` as "250 to 300", and e.g., i.e., etc. and vs. as words.
- Applies your own drop patterns and pronunciation replacements from the config.

The server then normalizes URLs, emails, phone numbers, units and remaining symbols, via
`[server.normalization_options]`. If the filters remove everything from a short input (a single
word, say), the tool falls back to only the Unicode and Markdown repairs.

## Config

`~/.config/clipspeak/config.toml`, see [`config.example.toml`](config.example.toml).
The API key, if any, is stored separately in `~/.local/share/clipspeak/api-key` (mode 600), so it
never ends up in a dotfiles repo that manages `config.toml`.

## Build

```
cd packaging && makepkg -si
```

Requires only `python` and `wl-clipboard`. A player (`pipewire-audio`, `mpv` or `libpulse`),
`libnotify` and `python-ftfy` are optional. Tests: `python -m unittest discover -s tests`.
