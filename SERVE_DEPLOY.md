# Microscopy Studio on SciLifeLab Serve (web version, no VPN)

How it works:

    browser (anywhere) --HTTPS--> Serve (this image) --HTTPS, pinned certificate--> NX1 gateway 130.237.251.219:8400

* The image holds **no data, no accounts and no passwords**. Sign-in is checked by NX1 every time.
* NX1 treats every sign-in that comes through the web app as **from outside the lab**:
  the shared account (cbcs) is refused, and a personal account needs **password + 6-digit code** (2-factor).
* Users see only their own folders (same rules as the desktop app). The "files on this computer" feature is off in the web version.

---

## Part A. NX1: install gateway 2.2 (once, ~5 minutes)

From the laptop, copy the kit:

    scp -i .\1777 studio-kit-v2.2.0.tgz gauss@130.237.251.219:~/

On NX1 (`ssh -i .\1777 gauss@130.237.251.219`):

    cd ~ && rm -rf studio-kit && mkdir studio-kit && tar -xzf studio-kit-v2.2.0.tgz -C studio-kit && cd studio-kit
    bash install_v2.sh

Expected at the end: `gateway answers`, `worker 2.1.3 ...`, `91 passed, 0 failed`.

Give each person who will use the web app 2-factor (they scan the QR/key in Google Authenticator, Microsoft Authenticator, etc.):

    ~/miniconda3/envs/analysis/bin/python ~/studio-kit/server/studio_gateway.py totp anna

It prints a key in groups of 4 characters and an `otpauth://` link. Send the key to that person privately (not by e-mail together with the password).
In the app: "Add account" -> "Enter a setup key" -> paste the key, type "time based".

Optional (recommended): say which networks are "inside the lab", so the same rules also apply to anyone reaching NX1 directly:

    ~/miniconda3/envs/analysis/bin/python ~/studio-kit/server/studio_gateway.py lab "130.237.0.0/16,130.229.0.0/16"

Check:

    ~/miniconda3/envs/analysis/bin/python ~/studio-kit/server/studio_gateway.py list


## Part B. GitHub: public repository and image

1. On github.com: **New repository** -> name `microscopy-studio` -> **Public** -> Create.
2. Upload the contents of the kit (everything in the `studio-kit-v2.2.0` folder, including the hidden `.github` folder and `.dockerignore`).
   Easiest: GitHub Desktop, or on NX1:

        cd ~/studio-kit && git init -b main && git add . && git commit -m "Microscopy Studio 2.2.0"
        git remote add origin https://github.com/<your-user>/microscopy-studio.git && git push -u origin main

3. Add NX1's certificate (public, not a secret; the web app trusts exactly this server):

        cp /data/omezarr/studio/tls.crt ~/studio-kit/web/gateway.crt
        cd ~/studio-kit && git add web/gateway.crt && git commit -m "NX1 certificate" && git push

4. Make the image:

        git tag v2.2.0 && git push origin v2.2.0

   GitHub -> **Actions** shows "web image" running (~2 minutes, green tick when done).
5. Make the image public (Serve can only pull public images): GitHub -> your profile -> **Packages** -> `microscopy-studio`
   -> **Package settings** -> **Change visibility** -> **Public**.

Every new version needs a **new tag** (v2.2.1, v2.2.2 ...). Serve does not re-pull a tag it already deployed.

## Part C. Serve: the custom app

serve.scilifelab.se -> your project -> **Create** -> **Custom app**:

| field | value |
|---|---|
| Name | Microscopy Studio |
| Image | `ghcr.io/<your-user>/microscopy-studio:v2.2.0` (lower case) |
| Port | `8410` |
| Hardware | 2 vCPU, 4 GB RAM (default is enough) |
| Visibility | **Link-only** to start; Public later if you want it listed |
| Mount path | leave empty (the app stores nothing) |

Save, wait until the status is **Running**, then open:

    https://<your-subdomain>.serve.scilifelab.se/diag

* `"gateway_answers": true` -> Serve reaches NX1. Go to step D.
* `"gateway_answers": false` with "timed out" -> the KI/SciLifeLab firewall blocks Serve. Ask IT to open TCP 8400 on 130.237.251.219
  for the address shown in `"outgoing_ip"`. (Or tell Claude, there are other ways.)
* "certificate verify failed" -> `web/gateway.crt` is not NX1's current certificate. Redo B3 and B4 with a new tag.

## Part D. Tell NX1 about the web app (needed, do not skip)

Take `"outgoing_ip"` from /diag (tested 4 Dec 2026: 130.237.255.79) and on NX1:

    ~/miniconda3/envs/analysis/bin/python ~/studio-kit/server/studio_gateway.py proxy "130.237.255.79"

This does two things: NX1 sees each visitor's real address (lockout after wrong passwords hits only that visitor, and the audit
log shows who came from where), and every sign-in through the web app is treated as from outside (shared account refused, code needed).

**Until this is done, do not share the link**: without it, and without `lab` networks set, NX1 would count the web app as inside the lab.

## Part E. Use

Open `https://<your-subdomain>.serve.scilifelab.se`, sign in with personal user name + password, then the 6-digit code.
Sessions end after 8 hours, or 2 hours without use.

## Serve's rules (checked)

* Code public on GitHub: yes. No data or secrets in the image: yes (the certificate is public).
* Runs as user 1000, port 3000-9999, linux/amd64: yes.
* Serve asks apps not to keep their own user database. This app keeps none: accounts live on NX1. Because the app passes
  sign-ins through to a lab server, it is worth a short e-mail to serve@scilifelab.se before making it Public.
