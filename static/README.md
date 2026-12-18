# VoicePay demo logo, final (concept A, wave bubble)

Copy every file in this folder into the repo's static/ folder:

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

Add to static/index.html inside <head>:

    <link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
    <link rel="icon" href="/static/favicon.ico" sizes="any">
    <link rel="apple-touch-icon" href="/static/apple-touch-icon.png">

Header, replacing the current text logo:

    <img src="/static/logo.svg" alt="VoicePay demo" height="32">

(The /static/ prefix assumes FastAPI mounts the folder at /static; adjust if app.py mounts it elsewhere.)
Wordmark text is outlined (Inter Bold), so no font is needed. Colours: #2A78D6, #1B5BAE, #EAF2FC.
