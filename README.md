<img src="assets/nfc-signal.png" alt="NFC Workflows" width="88">

# NFC Workflows

Tap a card you already carry to run a saved series of desktop actions on Linux. Assign a different workflow to each compatible card. The laptop remembers the assignments across restarts. Nothing is written to the cards.

| Card | Example workflow |
| --- | --- |
| Metro card | Open your editor, project folder and issue tracker |
| Library card | Open your reading folder and course website, then show a reminder |

A card needs a repeatable public identifier. Two cards that report the same identifier cannot be told apart. Android phones can also present a saved text shortcut using an existing tag emulator. This feature is experimental.

## Install on Ubuntu

Use a Linux desktop with a working kernel NFC reader named `nfc0`, Python 3.11 or later, Tk, PyGObject with GIO, and a graphical polkit agent. The reader helper needs Linux procfs and memfd sealing. The desktop integration targets GNOME with systemd-logind. No pip environment is required.

```sh
sudo apt install git python3-tk python3-gi gir1.2-glib-2.0 gir1.2-dbusmenu-glib-0.4 libnotify-bin pkexec rfkill x11-xserver-utils xdg-desktop-portal-gnome
git clone https://github.com/omerabdullah626/nfc-workflows.git
cd nfc-workflows
/usr/bin/python3 app.py --install
/usr/bin/python3 app.py
```

Run the app as your normal user. Installation creates a menu shortcut and enables **Start at login** for this account. Both entries point to this checkout. If you move it, rerun the install command there.

## Stop repeated password prompts

Quit NFC Workflows, then run this once in the repository from your normal account on a systemd laptop. Review the setup script before granting administrator access.

```sh
sudo /usr/bin/python3 -I -S reader_setup.py
```

Reopen NFC Workflows. Your saved cards and login preference stay in place. With this option enabled, starting the app and signing in after reboot use the reader service without a password prompt. Keep the NFC radio enabled. This setting only affects NFC Workflows.

The installer copies a fixed reader into `/usr/local/lib/nfc-workflows-monitor.py` and installs two units under `/etc/systemd/system`. The system manager listens on `/run/nfc-workflows.sock` with mode 0600 for the installing account. Any process running as that account can request reader events. Installing again for another account replaces the previous assignment.

The helper starts on demand as a separate dynamic user with CAP_NET_ADMIN for kernel NFC operations. It can create only NFC and netlink sockets. It exits on disconnect. The GUI, database and actions remain under your desktop account. The setup does not give the Python interpreter permanent privileges or change sudo or polkit policies.

- Check the listener with `systemctl status nfc-workflows.socket`. If it is installed but unavailable, the app reports an error instead of prompting again.
- To update the installed helper after a reader code change, quit and rerun setup. Pulling GUI updates alone does not replace system files.
- To restore the original per-launch prompt, quit and run `sudo /usr/bin/python3 -I -S reader_setup.py --remove`. Assignments are preserved.

## Pair and use a card

1. Enable NFC, quit other reader apps and keep cards away from the reader.
2. Choose **Pair first card** or **Add card**. Approve the system reader prompt if requested.
3. Present one card, lift it completely and wait for the second tap prompt. Tap the same card again. The earlier five-tap experiment discarded its results, so pair even a card you tested before.
4. Name the workflow. Add up to 20 actions using installed applications, local folders, HTTPS websites and desktop notifications. Arrange them in the desired order and choose **Save workflow**.
5. Lift the card, wait about three seconds and tap again. **Run now** tests the actions without a tap. Repeat the setup for each additional card.

Actions are submitted in order. Apps can finish opening in a different order. An error stops the remaining steps. A tap while the editor is open or another workflow is running cannot queue a second run. Use **Edit** to change actions or replace a card. Saving commits the change. Cancel keeps the original assignment.

**Folder** opens the desktop folder chooser through the XDG portal. On GNOME, this uses the system file picker. Editing an existing folder starts there when available. Cancel keeps the original action. Only local paths are accepted. A basic Tk chooser is available if the portal cannot open.

## Android shortcuts

Android HCE can present a different [identifier on every tap](https://developer.android.com/develop/connectivity/nfc/hce). The desktop uses a short public text record for these taps. Two phones sharing the same text will trigger the same workflow.

### Tap from the home screen

On an unlocked Android phone with NFC and HCE, try [NFC Bro v1.0.0](https://github.com/MarcoZorn/nfc-bro/releases/tag/v1.0.0). This is a third-party GitHub APK. Its [Android service](https://github.com/MarcoZorn/nfc-bro/blob/v1.0.0/app/src/main/java/it/zorn/nfcbro/hce/NdefHceService.kt) responds with the saved tag when the reader selects it. Its public text is available to nearby readers while broadcasting, so use a harmless shortcut name.

1. In **Emulate**, select **Text**, enter `work` and tap **Save payload**. For an existing assignment, use the exact same text as before.
2. Turn on **Broadcast as an NDEF tag** and press Home. Leave phone NFC enabled. If Android asks which app should respond, choose NFC Bro.
3. For a new shortcut, choose **Android setup** in NFC Workflows. Tap twice, lifting the phone for three seconds between taps. Save a notification as a first test.
4. With the laptop listening, unlock the phone and tap again from the home screen. No app launch should be needed. Screen-off operation depends on the device. The desktop reader has been tested with simulated NFC Bro responses.

### Manual emulation

[NFC NDEF Tag Emulator by MaxSoft](https://play.google.com/store/apps/details?id=com.maxsoft.ndeftagemulator) also works. Select **Text**, save a tag in **My Tags**, tap **Emulate**, and keep its screen open. Restart emulation between taps if it stops. Use **Android setup** for a new assignment.

The reader tries the NFC Forum Type 4 NDEF application only on ISO 14443-A targets reporting a random ID. It accepts one short UTF-8 Text record containing 1–48 ASCII letters, digits, underscores or hyphens. The prefix `nfcwf:` is optional. Labels are case-sensitive and the prefix counts as part of the label, so use the same saved tag each time. It never treats the text as a command or URL. The desktop stores only a keyed comparison value for the label. Anyone can reproduce a public tag, so never use this for authentication. Two real MaxSoft taps with changing Android IDs were matched on a Linux NXP reader. Compatibility can vary by handset and reader.

If a phone is detected but the app cannot select its NFC application, lift it, restart **Emulate** and tap again. Android setup ignores ordinary card IDs. To diagnose the exchange, quit Workflows and run `sudo /usr/bin/python3 -I -S nfc_monitor.py --check-phone` from this checkout. Present the same tag twice, waiting for the removal prompt. This prints protocol status and sizes without printing IDs, tag text or comparison values. It exits after two successful reads, or press Ctrl+C.

## Adjust text size

The window sizes itself to fit individual displays, including stacked monitors. You can drag its edges to resize it. The editor reserves room for the action list and Save button. Use **A−** and **A+** in the top right to resize text, controls and the window. You can also use **Ctrl + −** and **Ctrl + +**. **Ctrl + 0** resets the size. The app remembers your zoom level between launches, and you can change it while editing a workflow.

## Background operation and restarts

- The **NFC Workflows** icon appears in the top bar while the app is running, including hidden startup. Click it to see reader status, open the window, pause or resume workflows, or quit. Pause and Quit are disabled while editing to protect unsaved changes.
- On GNOME, enable the Ubuntu AppIndicators extension for the top-bar menu. Other desktops need a StatusNotifierItem host. If the panel is unavailable, the Applications launcher still works.
- **Hide** on the dashboard keeps listening. Open **NFC Workflows** from Applications to bring the same window back. **Quit** or closing the window stops the reader for this session.
- **Pause** persists across restarts. **Disable** affects just the selected workflow.
- With **Start at login** enabled, the app starts hidden after desktop sign-in if at least one workflow is enabled and listening is unpaused. Keep NFC enabled. Without the optional reader service, Linux may request authorization each time the reader starts, including after a reboot. The app never stores a password.
- If you see **NFC off**, select **Turn on NFC**. This asks rfkill to unblock only the laptop’s nfc0 radio and starts the reader. Hardware blocks and system permissions still apply. For **Reader offline**, close competing reader apps and select **Retry**. If a card was on the reader at startup, lift it and wait before tapping.
- The runner checks for an active, unlocked session before each action using logind and the desktop screensaver service. If it cannot confirm this, it blocks execution. Unlock and tap again.

## How it works

| File | Responsibility |
| --- | --- |
| `app.py` | Tk dashboard, single-instance window, reader events and background execution |
| `indicator.py` | Desktop panel icon, reader status and menu commands over the session bus |
| `editor.py` | Two-tap enrollment, application picker and ordered action editor |
| `workflows.py` | Validation, SQLite storage, pairing and repeated-tap filtering |
| `reader_setup.py` | Optional systemd socket and reader installation |
| `folder_picker.py` | Native desktop folder selection and local path validation |
| `desktop.py` | Login and menu entries, session checks, GIO launches and notifications |
| `nfc_launcher.py`, `nfc_monitor.py` | Connect to the installed reader or launch a sealed copy through pkexec, then receive Linux NFC events |

The helper waits for kernel events when idle. While a card is present it checks for removal, allowing two seconds of silence on readers that omit removal events. The app filters repeated detections and brief dropouts. A different card can be recognized immediately. Known random, non-unique, ambiguous or missing identifiers cannot be paired.

The helper turns an NFCID1 or ISO 15693 UID into a keyed comparison value. The app saves that value, its local comparison key, settings and workflow definitions in `~/.local/share/nfc-workflows/workflows.sqlite3` (under `$XDG_DATA_HOME` if configured). The database is private to the user and unencrypted. Keep secrets out of URLs and notification text. Back up the entire database with the app closed to preserve assignments.

Raw identifiers are never saved. Stable cards use the public identifier alone. For random-ID Type 4 targets, the helper attempts a bounded public NDEF read. Actions always come from the local workflow. Only the reader helper runs with elevated privileges. **Use cards for low-risk shortcuts only.** Identifiers may be copied, shared or change over time. They cannot prove who is holding a card.

## Verify a change

```sh
/usr/bin/python3 -B -m unittest discover -v
```

Tests use simulated reader events and temporary databases. GUI tests require a display and skip when unavailable. For a hardware check, give two cards different notifications, hold each in place to check for repeats, then restart and sign in. Authorize the reader if prompted and verify both cards again before opening the dashboard.

Derived from [Laptop NFC Switch](https://github.com/omerabdullah626/laptop-nfc-switch/tree/e4af852), reusing its Linux reader, sealed launcher and icon. The full radio controls remain in that separate project.
