# Compila Nexo y sus 4 apps en una carpeta lista para usar.
#   .\construir.ps1 [-Salida ..\compilado]
# Necesita Python 3.13 y los paquetes de requisitos.txt.  El motor de Chispa (llama.cpp, Vulkan) va en apps\chispa\bin\llama.
param([string]$Salida = "$PSScriptRoot\..\compilado", [string]$Python = "py", [string]$PythonChispa = "py")
$ErrorActionPreference = "Stop"
$src = $PSScriptRoot
New-Item -ItemType Directory -Force $Salida | Out-Null
$Salida = (Resolve-Path $Salida).Path
$trabajo = Join-Path $Salida "_trabajo"
$final = Join-Path $Salida "Nexo"

if (-not (Test-Path "$src\apps\chispa\bin\llama\llama-server.exe")) {
    throw "Falta apps\chispa\bin\llama\llama-server.exe (descárgalo de github.com/ggml-org/llama.cpp, versión Windows Vulkan x64)."
}
if (Test-Path $final) { Remove-Item -Recurse -Force $final }
New-Item -ItemType Directory -Force "$final\apps" | Out-Null

function Compilar($py, $carpeta, $argumentos) {
    Push-Location $carpeta
    try {
        & $py -m PyInstaller --noconfirm --clean --log-level WARN --workpath "$trabajo\work" --distpath "$trabajo\dist" @argumentos
        if ($LASTEXITCODE -ne 0) { throw "PyInstaller falló en $carpeta" }
    } finally { Pop-Location }
}
$comun = "$src\comun"
$fuera = "--exclude-module", "webview", "--exclude-module", "clr", "--exclude-module", "clr_loader", "--exclude-module", "pythonnet", "--exclude-module", "PySide6"

Compilar $PythonChispa "$src\apps\chispa" @("Chispa.spec")
Compilar $Python "$src\apps\encuadre" @("Encuadre.spec")
Compilar $Python "$src\apps\crisalida" (@("--windowed", "--noupx", "--name", "Crisalida", "--specpath", $trabajo, "--paths", $comun,
    "--icon", "$src\apps\crisalida\icono.ico", "--add-data", "$src\apps\crisalida\icono.ico;.", "--add-data", "$src\apps\crisalida\icono.png;.",
    "--collect-all", "customtkinter", "--collect-all", "tkinterdnd2") + $fuera + @("app.py"))
Compilar $Python "$src\apps\grabadora" (@("--windowed", "--noupx", "--name", "Grabadora", "--specpath", $trabajo, "--paths", $comun,
    "--collect-all", "customtkinter", "--collect-all", "tkinterdnd2", "--collect-all", "pyaudiowpatch") + $fuera + @("grabadora.pyw"))
Compilar $Python "$src" @("--windowed", "--noupx", "--name", "Nexo", "--specpath", $trabajo, "--paths", $comun, "--paths", "$src\apps\encuadre",
    "--icon", "$src\nexo.ico", "--collect-all", "webview", "--collect-all", "clr_loader", "--collect-all", "pythonnet",
    "--exclude-module", "PySide6", "--exclude-module", "tkinter", "--exclude-module", "numpy", "nexo.pyw")

Copy-Item "$trabajo\dist\Nexo\*" $final -Recurse
Copy-Item "$trabajo\dist\Chispa" "$final\apps\chispa" -Recurse
New-Item -ItemType Directory -Force "$final\apps\encuadre" | Out-Null
Copy-Item "$trabajo\dist\Encuadre.exe" "$final\apps\encuadre\"
Copy-Item "$trabajo\dist\Crisalida" "$final\apps\crisalida" -Recurse
Copy-Item "$trabajo\dist\Grabadora" "$final\apps\grabadora" -Recurse

# Lo pesado NO va en el paquete: se descarga la primera vez desde sus sitios oficiales
foreach ($sobra in "$final\apps\chispa\_internal\nvidia", "$final\apps\chispa\_internal\imageio_ffmpeg\binaries") {
    if (Test-Path $sobra) { Remove-Item -Recurse -Force $sobra }
}
Get-ChildItem $final -Recurse -File | Where-Object { $_.Name -match '^(cublas|cudnn|cublasLt|nvrtc|ffmpeg\.exe|ffprobe\.exe)' } | Remove-Item -Force

Copy-Item "$src\ui" "$final\ui" -Recurse
Copy-Item "$src\nexo.ico" $final
Set-Content "$final\nexo.raiz" "Carpeta principal de Nexo (no borrar)." -Encoding utf8
foreach ($f in "LEEME.md", "LICENSE", "LICENCIAS_DE_TERCEROS.md") { Copy-Item "$src\$f" $final }
Write-Host "Listo: $final"
