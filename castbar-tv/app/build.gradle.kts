plugins { id("com.android.application"); id("org.jetbrains.kotlin.android") }
android {
    namespace = "com.castbar.tv"
    compileSdk = 35
    defaultConfig { applicationId = "com.castbar.tv"; minSdk = 26; targetSdk = 35; versionCode = 1; versionName = "0.1.0" }
    compileOptions { sourceCompatibility = JavaVersion.VERSION_17; targetCompatibility = JavaVersion.VERSION_17 }
    kotlinOptions { jvmTarget = "17" }
}
dependencies {
    implementation("androidx.media3:media3-exoplayer:1.8.0")
    implementation("androidx.media3:media3-exoplayer-hls:1.8.0")
    implementation("androidx.media3:media3-exoplayer-dash:1.8.0")
    implementation("androidx.media3:media3-ui:1.8.0")
    implementation("org.nanohttpd:nanohttpd:2.3.1")
}
