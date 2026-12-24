; Instalador de Nexo (Inno Setup 6). Se instala por usuario, sin permisos de administrador,
; porque Nexo guarda dentro de su carpeta la IA descargada y tus datos.
#define Origen "..\compilado\Nexo"
#define Version "1.0.0"

[Setup]
AppId={{7C1E5B2A-4E0B-4F55-9C1D-NEXOPUBLICO1}
AppName=Nexo
AppVersion={#Version}
AppPublisher=Nexo (código abierto)
DefaultDirName={localappdata}\Programs\Nexo
DisableDirPage=no
UsePreviousAppDir=yes
DefaultGroupName=Nexo
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\publicar
OutputBaseFilename=Instalar-Nexo-{#Version}
SetupIconFile=nexo.ico
UninstallDisplayIcon={app}\Nexo.exe
LicenseFile=LICENSE
InfoBeforeFile=aviso_instalador.txt
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Languages]
Name: "es"; MessagesFile: "compiler:Languages\Spanish.isl"

[Tasks]
Name: "escritorio"; Description: "Crear un acceso directo en el escritorio"

[Files]
Source: "{#Origen}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Nexo"; Filename: "{app}\Nexo.exe"
Name: "{userdesktop}\Nexo"; Filename: "{app}\Nexo.exe"; Tasks: escritorio

[Run]
Filename: "{app}\Nexo.exe"; Description: "Abrir Nexo"; Flags: nowait postinstall skipifsilent

[Code]
procedure CurUninstallStepChanged(Paso: TUninstallStep);
begin
  if (Paso = usPostUninstall) and (not UninstallSilent) then
  begin
    if DirExists(ExpandConstant('{app}\IA')) then
      if MsgBox('¿Borrar también la IA descargada (unos 26 GB)?', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(ExpandConstant('{app}\IA'), True, True, True);
    if DirExists(ExpandConstant('{app}\datos')) then
      if MsgBox('¿Borrar también tus datos de Nexo (estilos, ajustes e historial)? Esto no se puede deshacer.',
                mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(ExpandConstant('{app}\datos'), True, True, True);
  end;
end;
