#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif

[Setup]
AppId={{093F63D7-501E-4D2A-A22F-9E2307722726}
AppName=Subtitle Workbench
AppVersion={#AppVersion}
AppPublisher=Subtitle Workbench
AppPublisherURL=https://github.com/sharull9/video-sub-generator
DefaultDirName={localappdata}\Programs\Subtitle Workbench
DefaultGroupName=Subtitle Workbench
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupIconFile=..\brand\app.ico
UninstallDisplayIcon={app}\Subtitle Workbench.exe
OutputDir=..\dist\installer
OutputBaseFilename=Subtitle-Workbench-{#AppVersion}-Windows-x64-Setup
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no

[Files]
Source: "..\dist\Subtitle Workbench\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Tasks]
Name: desktopicon; Description: "Create a desktop shortcut"; Flags: unchecked

[Icons]
Name: "{group}\Subtitle Workbench"; Filename: "{app}\Subtitle Workbench.exe"
Name: "{autodesktop}\Subtitle Workbench"; Filename: "{app}\Subtitle Workbench.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Subtitle Workbench.exe"; Description: "Open Subtitle Workbench"; Flags: nowait postinstall skipifsilent
