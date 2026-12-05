; Inno Setup 6 - instala o ControlePS4 + driver ViGEmBus
#define AppNome "Controle PS4 Virtual"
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
Source: "redist\{#ViGEm}"; DestDir: "{tmp}"; Flags: deleteafterinstall; Check: PrecisaViGEm

[Icons]
Name: "{group}\Iniciar Controle PS4"; Filename: "{app}\{#AppExe}"
Name: "{group}\Descobrir botões do controle"; Filename: "{app}\{#AppExe}"; Parameters: "--descobrir"
Name: "{group}\Editar configuração"; Filename: "{app}\{#AppExe}"; Parameters: "--config"
Name: "{group}\Desinstalar"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Controle PS4"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon
Name: "{commonstartup}\Controle PS4"; Filename: "{app}\{#AppExe}"; Tasks: autostart

[Run]
; Instala o driver em modo silencioso, só se ainda não existir
Filename: "{tmp}\{#ViGEm}"; Parameters: "/exenoui /qn /norestart"; StatusMsg: "Instalando o driver ViGEmBus..."; Flags: waituntilterminated; Check: PrecisaViGEm
Filename: "{app}\{#AppExe}"; Parameters: "--descobrir"; Description: "Abrir o assistente para descobrir os botões agora"; Flags: postinstall nowait skipifsilent unchecked

[Code]
function PrecisaViGEm: Boolean;
begin
  Result := not RegKeyExists(HKLM, 'SYSTEM\CurrentControlSet\Services\ViGEmBus');
end;
