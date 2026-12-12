; Inno Setup 6 - instala o ControlePS4 + driver ViGEmBus
#define AppNome "Emulador de Controles"
#define AppVersao "1.0"
#define AppExe "controle_ps4.exe"
#define ViGEm "ViGEmBus_1.22.0_x64_x86_arm64.exe"

[Setup]
AppId={{B7E3C1A4-5D2F-4E8B-9A61-3C0F7D2E9B15}
AppName={#AppNome}
AppVersion={#AppVersao}
DefaultDirName={autopf}\ControlePS4
DefaultGroupName={#AppNome}
PrivilegesRequired=admin
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=saida
OutputBaseFilename=Instalador_ControlePS4
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName={#AppNome}

[Languages]
Name: "brazilianportuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Tasks]
Name: "desktopicon"; Description: "Criar atalho na Área de Trabalho"; Flags: unchecked
Name: "autostart"; Description: "Iniciar automaticamente com o Windows"; Flags: unchecked

[Files]
Source: "dist\{#AppExe}"; DestDir: "{app}"; Flags: ignoreversion
Source: "assets\*"; DestDir: "{app}\assets"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist
Source: "redist\{#ViGEm}"; DestDir: "{tmp}"; Flags: deleteafterinstall; Check: PrecisaViGEm

[Icons]
Name: "{group}\Emulador de Controles"; Filename: "{app}\{#AppExe}"
Name: "{group}\Desinstalar"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Emulador de Controles"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon
Name: "{commonstartup}\Emulador de Controles"; Filename: "{app}\{#AppExe}"; Parameters: "--minimizado"; Tasks: autostart

[Run]
; Instala o driver em modo silencioso, só se ainda não existir
Filename: "{tmp}\{#ViGEm}"; Parameters: "/exenoui /qn /norestart"; StatusMsg: "Instalando o driver ViGEmBus..."; Flags: waituntilterminated; Check: PrecisaViGEm
Filename: "{app}\{#AppExe}"; Description: "Abrir o Emulador de Controles agora"; Flags: postinstall nowait skipifsilent

[Code]
function PrecisaViGEm: Boolean;
begin
  Result := not RegKeyExists(HKLM, 'SYSTEM\CurrentControlSet\Services\ViGEmBus');
end;
