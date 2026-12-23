# Validate the Linux desktop application

**Status: the full Electron application has not been launched for this build.**
The development environment could not download the Electron program. What was
tested instead: the React interface in Chromium, the sidecar over HTTP, and the
request rules in `desktop/security.js` under Node.js. The window, the preload
bridge, the renderer sandbox and the packaged application are unproven.

Use a normal graphical Linux session and a normal user, not root.

## 1. Install and run the automated check

```sh
cd linux-vortex-terminal
npm ci
node scripts/ensure-electron.js --required     # downloads Electron, or fails with instructions
npm run build
npm run test:native                            # real Electron, preload bridge and sidecar
```

Without a display, use `xvfb-run -a npm run test:native`. This test starts
Electron with `--no-sandbox`, so it does **not** prove the renderer sandbox.

## 2. Start it normally, with test data

```sh
T=$(mktemp -d)
VORTEX_DATA_DIR=$T/data VORTEX_CONFIG_DIR=$T/config VORTEX_RUNTIME_DIR=$T/run npm start
```

If it stops with a `chrome-sandbox` or namespace error, fix that system setting.
Do not add `--no-sandbox`: it removes a security boundary.

## 3. Check by hand

Record pass or fail, the distribution, the desktop, and X11 or Wayland.

| # | Do | Expect |
| --- | --- | --- |
| 1 | Start, then look at the top bar | Sidecar connected, version 0.3.0, no error window |
| 2 | Minimise, maximise, restore, move, resize | All work |
| 3 | `ss -ltnp \| grep python3` | The sidecar listens on `127.0.0.1` only |
| 4 | Run `whoami` | Real output with exit status |
| 5 | Ask for something that needs approval, then reject it | The review opens and nothing runs |
| 6 | Ask for a blocked action (Guardian Block Demo) | Refused; no approval is offered |
| 7 | Open **Host Shell**, type `echo ok`, close it | Output appears; the session ends |
| 8 | Open Local AI | Real Ollama state. The Environment tab shows this computer. |
| 9 | With an approved model, run `@fast whoami` | The result appears first, then "review is running", then the review text |
| 10 | Switch conversation during a review, then return | The review appears only in its own conversation |
| 11 | Run a council that takes more than 5 minutes | An answer, not a network error |
| 12 | Press **Stop** during a review | The review ends, and Ollama becomes idle |
| 13 | Click a web link | It opens in the system browser |
| 14 | In developer tools: `await vortexApi.request('/api/not-allowed')` | Rejected |
| 15 | In developer tools: `typeof require` | `"undefined"` |
| 16 | Close the window, then `pgrep -af vortex_backend` | No process from this run |
| 17 | Kill the sidecar while the window is open | A clear error, then the app closes |

Checks 14 and 15 need developer tools. If your build has no way to open them,
record them as not tested.

## 4. Check the package

```sh
npm run package:deb
sudo apt install ./<the .deb path that the build printed>
```

Start it from the desktop menu and repeat checks 1 to 9 and 16. Remove it again
and confirm that your data directory is still there.

Desktop validation passes only when every row passes on each distribution that
you intend to support. Attach the versions and results to the release.
