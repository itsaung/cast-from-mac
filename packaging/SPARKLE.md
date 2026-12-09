# CastMyMac updates

CastMyMac 0.1.6 is the first version that can include Sparkle. The update-enabled build adds **Check for Updates…** to the menu bar. Sparkle handles its normal opt-in for background checks and validates signed feeds and downloads.

## Build an update-enabled app

1. Download and extract the [official Sparkle distribution](https://github.com/sparkle-project/Sparkle/releases/latest). Use Sparkle 2.9 or later in the 2.x series.
2. Run `bin/generate_keys --account com.aung.castbar` from the extracted directory. It keeps the private key in your macOS Keychain and prints the public key. Use the same key for later versions.
3. Host `appcast.xml` as an asset on the public `castmymac-updates` release in `itsaung/cast-from-mac`. Keep this release tag stable so installed apps can always reach the feed.
4. From `packaging/`, set the paths and public key, then run the usual py2app build.

   ```sh
   export CASTMYMAC_SPARKLE_FRAMEWORK='/absolute/path/to/Sparkle.framework'
   export CASTMYMAC_UPDATE_FEED_URL='https://github.com/itsaung/cast-from-mac/releases/download/castmymac-updates/appcast.xml'
   export CASTMYMAC_UPDATE_PUBLIC_KEY='<public key printed by generate_keys>'
   .build-venv/bin/python setup.py py2app
   ```

   A local build with these three variables unset omits Sparkle. For public distribution, sign the complete app, including its Sparkle helpers, with Developer ID and notarize the final artifact before generating signatures for the update feed. See [Apple's notarization guide](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution/) and the [Sparkle setup guide](https://sparkle-project.org/documentation/).

## Publish an update

1. Increase the build version in `setup.py`. Use the same feed address, public key, and app bundle identifier as the installed version.
2. Put the final DMG or ZIP into your local updates directory. Keep the same architecture and version naming for that feed.
3. Generate the signed feed from the Sparkle distribution. Keep the generated `appcast.xml` intact so its signature stays valid.

   ```sh
   bin/generate_appcast --account com.aung.castbar \
     --download-url-prefix 'https://github.com/itsaung/cast-from-mac/releases/download/castmymac-updates/' \
     /absolute/path/to/updates
   ```

4. Upload the archives and any generated delta files to the `castmymac-updates` release first, then replace its `appcast.xml` asset. Test the first release with two versions installed in sequence and confirm that **Check for Updates…** can install the newer version.

Users of 0.1.5 and earlier need to download the first update-enabled build once. See [Sparkle's publishing guide](https://sparkle-project.org/documentation/publishing/).
