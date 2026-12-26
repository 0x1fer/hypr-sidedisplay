#!/usr/bin/env bash
# Builds build/hypr-sidedisplay.apk with the Android SDK tools only.
# "./build.sh test" runs the plain Java tests and needs just a JDK.
set -euo pipefail
cd "$(dirname "$0")"

src=src/io/github/hyprsidedisplay

if [[ ${1:-} == test ]]; then
    rm -rf build/test
    mkdir -p build/test
    # Only the classes that do not depend on Android.
    javac --release 17 -Xlint:all -d build/test \
        "$src"/{Protocol,SendQueue,Connection,FrameLedger,InputMapper,Address,Stats}.java \
        "$src"/{ReferenceChain,Heartbeat,StreamControl,Recovery}.java \
        "$src"/{Transport,TcpTransport,UsbTransport,UsbLink}.java \
        "$src"/{KeyState,TextMirror,PenData,PenTap,AudioBuffer,AudioTuner,SoundSwitch}.java \
        test/io/github/hyprsidedisplay/*.java
    exec java -cp build/test io.github.hyprsidedisplay.Tests
fi
if [[ $# -ne 0 ]]; then
    echo "usage: $0 [test]" >&2
    exit 2
fi

sdk=${ANDROID_HOME:-$HOME/Android/Sdk}
tools=$sdk/build-tools/36.0.0
android_jar=$sdk/platforms/android-36/android.jar
for needed in "$android_jar" "$tools/aapt2" "$tools/d8" "$tools/zipalign" "$tools/apksigner"; do
    if [[ ! -e $needed ]]; then
        echo "missing: $needed" >&2
        exit 1
    fi
done

rm -rf build/classes build/dex build/res.zip build/base.apk build/aligned.apk \
    build/hypr-sidedisplay.apk
mkdir -p build/classes build/dex

"$tools/aapt2" compile --dir res -o build/res.zip
"$tools/aapt2" link -o build/base.apk -I "$android_jar" --manifest AndroidManifest.xml \
    --min-sdk-version 29 --target-sdk-version 35 --version-code 1 --version-name 0.1.0 \
    build/res.zip
javac --release 17 -classpath "$android_jar" -d build/classes "$src"/*.java
"$tools/d8" --release --min-api 29 --lib "$android_jar" --output build/dex \
    build/classes/io/github/hyprsidedisplay/*.class
(cd build/dex && zip -q ../base.apk classes.dex)
"$tools/zipalign" -f -p 4 build/base.apk build/aligned.apk

keystore=$HOME/.android/debug.keystore
if [[ ! -f $keystore ]]; then
    mkdir -p "$(dirname "$keystore")"
    keytool -genkeypair -keystore "$keystore" -storepass android -keypass android \
        -alias androiddebugkey -keyalg RSA -keysize 2048 -validity 10000 \
        -dname "CN=Android Debug,O=Android,C=US"
fi
"$tools/apksigner" sign --ks "$keystore" --ks-key-alias androiddebugkey \
    --ks-pass pass:android --key-pass pass:android \
    --out build/hypr-sidedisplay.apk build/aligned.apk
rm build/res.zip build/base.apk build/aligned.apk
echo "build/hypr-sidedisplay.apk"
