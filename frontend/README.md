# The web page

One page in three files, no build step. The backend serves this folder at `/static`.

| File | What |
|---|---|
| index.html | The structure of the page. It loads the other two |
| styles.css | How it looks: colours, layout, screen sizes |
| app.js | What it does: talks to the backend, draws the screens, signs payments |

`app.js` is an ordinary script, not a module, and loads at the end of the page because it uses the elements above it. The browser asks for a newer
version of each file on every visit, so a change shows after a normal reload.

Logo files:

| File | Use |
|---|---|
| logo.svg | Header logo on white or light backgrounds |
| logo-on-dark.svg | Header logo on the dark blue (#1B5BAE) bar |
| icon.svg | Icon only (e.g. assistant avatar, loading screen) |
| favicon.svg | Browser tab icon (modern browsers) |
| favicon.ico | 16+32 px fallback for older browsers |
| favicon-32.png | 32 px PNG favicon |
| apple-touch-icon.png | 180 px home-screen icon |
| icon-512.png | 512 px icon for a web manifest or social preview |

Wordmark text is outlined (Inter Bold), so no font is needed. Colours: #2A78D6, #1B5BAE, #EAF2FC.
