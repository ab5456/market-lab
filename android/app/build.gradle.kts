plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

val repoRoot = rootDir.parentFile
val genPyDir = layout.projectDirectory.dir("src/main/python_gen").asFile
val genAssetsDir = layout.projectDirectory.dir("src/main/assets_gen").asFile

val syncMarketLab = tasks.register<Sync>("syncMarketLab") {
    // Sync Python server and modules from repository root into generated Chaquopy source dir
    from(repoRoot) {
        include("app.py", "sm/**/*.py", "sx/**/*.py", "lab/**/*.py")
        exclude("**/__pycache__/**", "**/*.pyc")
    }
    into(genPyDir)
}

val syncMarketLabAssets = tasks.register<Sync>("syncMarketLabAssets") {
    from(repoRoot.resolve("web")) {
        into("web")
    }
    from(rootDir.resolve("seed_data")) {
        into("seed_data")
    }
    into(genAssetsDir)
}

android {
    namespace = "com.marketlab.app"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.marketlab.app"
        minSdk = 24
        targetSdk = 35
        versionCode = 18
        versionName = "1.0.17"

        ndk {
            // Python 3.13 on Chaquopy targets 64-bit devices (16 KB page-size friendly on Android 15/16)
            abiFilters += listOf("arm64-v8a")
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
        }
        debug {
            applicationIdSuffix = ""
            versionNameSuffix = ""
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    sourceSets {
        getByName("main") {
            assets.srcDirs("src/main/assets_gen")
        }
    }

    packaging {
        jniLibs {
            useLegacyPackaging = true
        }
    }
}

chaquopy {
    defaultConfig {
        version = "3.13"
        pip {
            install("numpy==1.26.2")
            install("pandas==2.1.3")
            install("tzdata")
            install("websocket-client")
        }
    }
    sourceSets {
        getByName("main") {
            srcDir("src/main/python")
            srcDir("src/main/python_gen")
        }
    }
}

tasks.named("preBuild") {
    dependsOn(syncMarketLab, syncMarketLabAssets)
}

tasks.configureEach {
    if (name.contains("PythonSources", ignoreCase = true) || name.contains("PythonRequirements", ignoreCase = true)) {
        dependsOn(syncMarketLab)
    }
    if (name.startsWith("merge") && name.endsWith("Assets")) {
        dependsOn(syncMarketLabAssets)
    }
    if (name.startsWith("generate") && name.endsWith("Assets")) {
        dependsOn(syncMarketLabAssets)
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.webkit:webkit:1.11.0")
    implementation("androidx.work:work-runtime-ktx:2.9.1")
}
