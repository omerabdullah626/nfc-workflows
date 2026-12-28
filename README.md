<img src="assets/nfc-signal.png" alt="NFC Workflows" width="88">

# NFC Workflows

Can the transit card or phone you already carry act as a shortcut on your laptop? This Linux experiment checks whether the built-in reader sees a repeatable identifier across five separate presentations. It does not run workflows yet.

Derived from [Laptop NFC Switch](https://github.com/omerabdullah626/laptop-nfc-switch/tree/e4af852). The project reuses the Linux monitor, sealed helper launcher and icon. The original app remains the place to control the radio or read public tag content.

## Run the experiment

Use a Linux desktop with Python 3.11+, Tkinter, a working kernel NFC device named `nfc0`, `pkexec`, procfs, memfd sealing and a graphical polkit agent. No pip packages are needed.

1. Enable the NFC radio and close other NFC apps, including Laptop NFC Switch. Keep cards and phones away from the reader.
2. Run `python3 app.py` as your normal user. Approve the expected system prompt for the helper.
3. Present one transit card. Lift it completely and wait for the next prompt. Repeat until the counter reaches five.
4. Select **Test phone**. Remove any cards from the phone case. Unlock Android, enable NFC and repeat with the phone alone. If the phone is never detected, choose **Finish early**. No payment or wallet approval is needed.
5. Select **Finish** to release the reader. Only the two summary lines are useful for feedback. Close the window to discard them.

## Interpret results

| Result | Meaning |
| --- | --- |
| Consistent in this test | Five observed identifiers matched in this session. This is a candidate for a low-risk shortcut. |
| Changing | Multiple identifiers appeared. Do not bind this item by ID. |
| Random ID reported / non-unique ID format | The identifier format is unsuitable for reliable selection. |
| No supported public ID | This prototype found neither a usable NFCID1 nor an ISO 15693 UID. |
| Multiple targets | Separate the items and restart the test. |
| No taps recorded | The reader did not report a presentation. This is different from an ID that changes. |
| Shared ID warning | The two groups overlapped. Do not assign different actions to them. |

A detection counter relies on removal events or a two-second gap in detections. If it advances while the item is held still, discard the result. Five matches do not establish long-term stability, global uniqueness or proof of ownership.

Android card emulation can present a fresh UID on every tap. A future phone integration could use an explicit opt-in companion app instead of attempting to identify a rotating UID. See [Android HCE](https://developer.android.com/develop/connectivity/nfc/hce) and [NXP's UID handling guide](https://www.nxp.com/docs/en/application-note/AN10927.pdf).

## Privacy and architecture

- The privileged helper uses Linux NFC discovery metadata and activates and releases each target. It sends no card-file commands, writes nothing to cards and does not attempt authentication.
- The helper compares IDs using a fresh random key per process. Only opaque session labels and diagnostic states reach the UI. There is no persistent enrollment, identifier log, analytics or network connection.
- Closing the window closes the control pipe. The helper stops discovery and releases controller power if it acquired it.
- The launcher verifies the helper against `nfc_monitor.sha256` and runs a sealed copy via `pkexec`. Trust the checkout before authorizing it. The local checksum cannot establish who authored a checkout.

Run `python3 -B -m unittest discover -v` for simulated hardware, protocol and GUI tests. The GUI test needs a display. After intentionally editing and reviewing the standalone helper, regenerate its checksum with `sha256sum nfc_monitor.py | cut -d ' ' -f1 > nfc_monitor.sha256`.
