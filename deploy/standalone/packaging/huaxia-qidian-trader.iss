#ifndef Stage
#error Stage required
#endif
#ifndef Out
#error Out required
#endif
[Setup]
AppId={{B32B9BA5-2E4C-440F-AD4E-7C1B52655F89}
AppName=华夏交易员端
AppVersion=1.0.0
AppVerName=华夏交易员端 1.0.0
AppPublisher=华夏交易员端
VersionInfoProductName=华夏交易员端
VersionInfoDescription=华夏交易员端离线安装程序
VersionInfoVersion=1.0.0.0
VersionInfoProductVersion=1.0.0.0
DefaultDirName={autopf}\Huaxia\HuaxiaQidian
DefaultGroupName=华夏交易员端
DisableDirPage=yes
DisableProgramGroupPage=yes
UsePreviousAppDir=no
UsePreviousGroup=no
PrivilegesRequired=admin
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
MinVersion=10.0.19041
OutputDir={#Out}
OutputBaseFilename=Huaxia-Qidian-Trader-Setup-1.0.0-x64
WizardStyle=modern
SetupIconFile={#Stage}\huaxia.ico
UninstallDisplayIcon={app}\HuaxiaQidian.exe
Compression=lzma2/fast
SolidCompression=no
LZMANumBlockThreads=2
DiskSpanning=no
SetupLogging=yes
RestartApplications=no
RestartIfNeededByRun=no
ChangesAssociations=no

[Languages]
Name: "cn"; MessagesFile: "{#ChineseMessages}"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "快捷方式"

[Files]
Source: "{#Stage}\HuaxiaQidian.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#Stage}\huaxia.ico"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#Stage}\*.ps1"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#Stage}\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#Stage}\SHA256SUMS"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#Stage}\app\*"; DestDir: "{app}\app"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#Stage}\runtime\*"; DestDir: "{app}\runtime"; Flags: ignoreversion recursesubdirs
Source: "{#Stage}\screen\*"; DestDir: "{app}\screen"; Flags: ignoreversion recursesubdirs
Source: "{#Stage}\payload\*"; DestDir: "{app}\payload"; Flags: ignoreversion nocompression

[Icons]
Name: "{group}\华夏交易员端"; Filename: "{app}\HuaxiaQidian.exe"; WorkingDir: "{app}"; AppUserModelID: "Huaxia.Qidian.Trader"
Name: "{autodesktop}\华夏交易员端"; Filename: "{app}\HuaxiaQidian.exe"; Tasks: desktopicon; WorkingDir: "{app}"; AppUserModelID: "Huaxia.Qidian.Trader"

[Run]
Filename: "{app}\HuaxiaQidian.exe"; Description: "打开华夏交易员端"; Flags: postinstall nowait skipifsilent runasoriginaluser

[UninstallRun]
Filename: "{app}\runtime\pythonw.exe"; Parameters: "-IB ""{app}\app\client.py"" --quit"; Flags: runhidden waituntilterminated skipifdoesntexist; RunOnceId: "CloseHuaxiaTraderUI"

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  if CompareText(RemoveBackslashUnlessRoot(ExpandConstant('{app}')),
                 RemoveBackslashUnlessRoot(ExpandConstant('{autopf}\Huaxia\HuaxiaQidian'))) <> 0 then
    Result := '请选择本产品固定的 Program Files 安装位置。'
  else
    Result := '';
end;
