# Third-party software, fonts and sounds

aqua's web page ships these files unchanged. Each keeps its own license.

| Component | Version | Files | License |
|---|---|---|---|
| [marked](https://github.com/markedjs/marked) | 12.0.2 | `src/aqua/static/vendor/marked.min.js` | MIT, Copyright (c) 2011-2024 Christopher Jeffrey |
| [DOMPurify](https://github.com/cure53/DOMPurify) | 3.4.17 | `src/aqua/static/vendor/purify.min.js` | Apache-2.0 or MPL-2.0, (c) Cure53 and other contributors |
| [PhotoSwipe](https://github.com/dimsemenov/PhotoSwipe) | 5.4.4 | `src/aqua/static/vendor/photoswipe.*` | MIT, (c) 2024 Dmytro Semenov |
| [diff2html](https://github.com/rtfpessoa/diff2html) | 3.8.14 | `src/aqua/static/vendor/diff2html.esm.js`, `diff2html.min.css` | MIT, Copyright (c) 2014-present Rodrigo Fernandes |
| [Inter](https://github.com/rsms/inter) | 4 (Fontsource 5.1.0) | `src/aqua/static/fonts/inter-*.woff2` | SIL OFL 1.1, `fonts/OFL-inter.txt` |
| [Source Serif 4](https://github.com/adobe-fonts/source-serif) | Fontsource 5.1.0 | `src/aqua/static/fonts/source-serif-4-*.woff2` | SIL OFL 1.1, `fonts/OFL-source-serif-4.txt` |
| [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono) | Fontsource 5.1.0 | `src/aqua/static/fonts/jetbrains-mono-*.woff2` | SIL OFL 1.1, `fonts/OFL-jetbrains-mono.txt` |

Full license texts: `src/aqua/static/vendor/LICENSE-marked.md`, `LICENSE-dompurify.txt`, `LICENSE-photoswipe.txt`,
and `src/aqua/static/fonts/OFL-*.txt`.

The app icons (`src/aqua/static/icons/`) were made for aqua and are under its MIT license.

## Notification sounds

The notification sounds in `src/aqua/static/sounds/` are dedicated to the public domain under
[CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/). They were trimmed, converted to mono MP3 and
loudness-matched for aqua; no attribution is required, but here are their sources:

| File | Source | Author | Original file |
|---|---|---|---|
| `bell.mp3` | [Bell dings/chimes](https://opengameart.org/node/53288) | PWL | `bell_ding2.wav` |
| `two-tone.mp3` | [UI Sounds](https://opengameart.org/content/ui-sounds-0) | HaelDB | `#2.wav` |
| `pop.mp3` | [3 Pop Sounds](https://opengameart.org/content/3-pop-sounds) | wubitog | `pop1.ogg` |
| `arpeggio.mp3` | [Interface Sounds](https://kenney.nl/assets/interface-sounds) | Kenney | `confirmation_001.ogg` |
| `glass-ping.mp3` | [Interface Sounds](https://kenney.nl/assets/interface-sounds) | Kenney | `glass_001.ogg` |
