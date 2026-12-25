#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{8F3B9C12-4A7E-4D1B-9E2F-6C8A3D5E1F04}}
AppName=Download Booster
AppVersion={#AppVersion}
AppPublisher=Download Booster
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\Download Booster
DefaultGroupName=Download Booster
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SourceDir=..
OutputDir=dist
OutputBaseFilename=DownloadBooster-Setup-v{#AppVersion}
SetupIconFile=assets\icon.ico
UninstallDisplayIcon={app}\DownloadBooster.exe
UninstallDisplayName=Download Booster
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=force
CloseApplicationsFilter=*.exe
RestartApplications=yes

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "dist\DownloadBooster\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Download Booster"; Filename: "{app}\DownloadBooster.exe"
Name: "{group}\Uninstall Download Booster"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Download Booster"; Filename: "{app}\DownloadBooster.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\DownloadBooster.exe"; Description: "{cm:LaunchProgram,Download Booster}"; Flags: nowait postinstall skipifsilent
Filename: "{app}\DownloadBooster.exe"; Flags: nowait; Check: WizardSilent
