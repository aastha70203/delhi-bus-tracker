# Putting the app on Google Play for testing

The site is already an installable web app. Google Play accepts it as a **Trusted Web Activity**: a thin Android
wrapper that opens the live site full-screen, with no browser bar. Nothing needs rewriting.

You need: a Google Play Console developer account (one-time US$25, with ID verification) and the live URL
(`https://delhi-bus-tracker.onrender.com`).

## 1. Build the Android package (about 10 minutes, no coding)
1. Open <https://www.pwabuilder.com>, paste the live URL, press **Start**, then **Package for stores → Android**.
2. Choose a **Package ID** that is yours and permanent, e.g. `com.yourname.delhibuses` (it can never change later).
   Keep the other defaults; set the app name to *Delhi Buses*.
3. Under signing key choose **New**. Download the zip. It contains the **`.aab`** (for Play), a signed **`.apk`**
   (for installing straight onto a phone to try it), and your **signing key + password file**.
   **Back the key and password up somewhere safe and never commit them.**

To just try it on your own Android phone first, copy the `.apk` over and open it (allow "install unknown apps").

## 2. Upload for testing
1. Play Console → **Create app** → fill in the name, language, free, accept the declarations.
2. **Testing → Internal testing → Create new release** → upload the `.aab`. Accept **Play App Signing** when asked.
3. **Testers** tab → create an email list (up to 100 Google accounts) → copy the **opt-in link** and send it to them.
   Internal testing needs no Google review; the app is usually installable within minutes to a few hours.

## 3. Remove the browser bar (Digital Asset Links)
Until this is set, the app shows a URL bar at the top because it cannot prove the site and the app belong together.
1. In Play Console → **Setup → App signing**, copy the **SHA-256 certificate fingerprint** of the *app signing key*.
   Also copy the fingerprint of your *upload key* (from PWABuilder's zip, `signing-key-info.txt`).
2. In Render → Environment add:
   * `ANDROID_PACKAGE` = your package id, e.g. `com.yourname.delhibuses`
   * `ANDROID_SHA256` = the fingerprints, comma separated, e.g. `AA:BB:…,CC:DD:…`
3. Redeploy, then open `https://delhi-bus-tracker.onrender.com/.well-known/assetlinks.json` — you should see your
   package and fingerprints (it returns 404 until both variables are set). Reinstall the app and the bar disappears.

## 4. Before a public release (not needed for testing)
* Play requires a **privacy policy URL** (the app sends the places you pick to the server to plan trips) and the
  **Data safety** form.
* Store listing: description, screenshots, 512×512 icon (`src/bustracker/static/icons/icon-512.png`), feature graphic.
* New personal developer accounts currently must run a **closed test** with a minimum number of testers for a
  minimum number of days before production is allowed; check the requirement in Play Console, it has changed before.
* Render's free plan sleeps when idle, so the first open can take a minute. A paid instance avoids that for a store app.
