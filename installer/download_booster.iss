#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif
#define MyAppName "Download Booster"

[Setup]
AppId={{8F3B9C12-4A7E-4D1B-9E2F-6C8A3D5E1F04}}
AppName={#MyAppName}
AppVersion={#AppVersion}
AppPublisher=Download Booster
PrivilegesRequired=admin
DefaultDirName={autopf}\{#MyAppName}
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
RestartApplications=no

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "dist\DownloadBooster\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Download Booster"; Filename: "{app}\DownloadBooster.exe"
Name: "{group}\Uninstall Download Booster"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Download Booster"; Filename: "{app}\DownloadBooster.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\DownloadBooster.exe"; Description: "{cm:LaunchProgram,Download Booster}"; Flags: nowait postinstall skipifsilent runasoriginaluser
Filename: "{app}\DownloadBooster.exe"; Flags: nowait skipifnotsilent runasoriginaluser

[Code]
function ExtractUninstallExecutable(const CmdLine: String): String;
var
  Trimmed: String;
  EndPos: Integer;
begin
  Trimmed := Trim(CmdLine);
  Result := '';
  if Trimmed = '' then
    Exit;
  if Trimmed[1] = '"' then
  begin
    Delete(Trimmed, 1, 1);
    EndPos := Pos('"', Trimmed);
    if EndPos > 0 then
      Result := Copy(Trimmed, 1, EndPos - 1)
    else
      Result := Trimmed;
  end
  else
  begin
    EndPos := Pos(' ', Trimmed);
    if EndPos > 0 then
      Result := Copy(Trimmed, 1, EndPos - 1)
    else
      Result := Trimmed;
  end;
end;

procedure UninstallLegacyPerUserInstall();
var
  UninstallKey: String;
  RawCmd: String;
  ExePath: String;
  ResultCode: Integer;
begin
  UninstallKey := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{8F3B9C12-4A7E-4D1B-9E2F-6C8A3D5E1F04}_is1';
  if not RegQueryStringValue(HKCU, UninstallKey, 'QuietUninstallString', RawCmd) then
    if not RegQueryStringValue(HKCU, UninstallKey, 'UninstallString', RawCmd) then
      Exit;

  ExePath := ExtractUninstallExecutable(RawCmd);
  if (ExePath <> '') and FileExists(ExePath) then
  begin
    Log('Migrating legacy per-user install via: ' + ExePath);
    if not Exec(ExePath, '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART', '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
      Log('Failed to execute legacy uninstaller, error code: ' + IntToStr(ResultCode))
    else
      Log('Legacy uninstaller exited with code: ' + IntToStr(ResultCode));
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
    UninstallLegacyPerUserInstall();
end;
