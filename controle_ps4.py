"""
Emulador de Controles (Windows): transforma controles USB genéricos em controles
virtuais (perfis PS2, PS3, PS4, PS5, Xbox 360 e Xbox Series X), com
vários controles ao mesmo tempo. O Windows enxerga DualShock 4 ou Xbox 360 (XInput).

Requisitos (rodando pelo código-fonte):
  1. Driver ViGEmBus instalado
  2. pip install vgamepad pygame

Uso:
  python controle_ps4.py               # abre a interface gráfica
  python controle_ps4.py --minimizado  # abre a interface já minimizada
  python controle_ps4.py --console     # roda sem interface (modo texto)
  python controle_ps4.py --descobrir   # mostra índices de botões/eixos no terminal
"""
import json
import math
import os
import queue
import shutil
import subprocess
import sys
import threading
import time

# permite ler o controle mesmo com outra janela em primeiro plano
os.environ.setdefault("SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", "1")

import pygame
import vgamepad as vg

if getattr(sys, "frozen", False):
    # Versão instalada (.exe): guarda a config em %APPDATA% (Program Files não é gravável)
    PASTA = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "ControlePS4")
    os.makedirs(PASTA, exist_ok=True)
else:
    PASTA = os.path.dirname(os.path.abspath(__file__))
ARQUIVO_CONFIG = os.path.join(PASTA, "config.json")

# ---------------------------------------------------------------- configuração
DIRECOES = ("cima", "baixo", "esquerda", "direita")
GRUPOS = ("dpad", "lstick", "rstick")


def fonte_botao(i):
    return {"tipo": "botao", "indice": int(i)}


def fonte_hat(i, x, y):
    return {"tipo": "hat", "indice": int(i), "x": int(x), "y": int(y)}


def fonte_eixo(i, sinal, repouso=0.0):
    return {"tipo": "eixo", "indice": int(i), "sinal": 1 if sinal > 0 else -1,
            "repouso": float(repouso)}


def fontes_combo(lista):
    """Normaliza um combo: aceita índices de botão (formato antigo) ou fontes completas."""
    out = []
    for f in lista or []:
        if isinstance(f, dict) and f.get("tipo") in ("botao", "hat", "eixo"):
            out.append(f)
        elif isinstance(f, (int, float)) and not isinstance(f, bool):
            out.append(fonte_botao(int(f)))
    return out


def chave_fonte(f):
    """Identidade de uma entrada física (para saber se duas fontes são a mesma)."""
    if f["tipo"] == "botao":
        return ("botao", f["indice"])
    if f["tipo"] == "hat":
        return ("hat", f["indice"], f.get("x", 0), f.get("y", 0))
    return ("eixo", f["indice"], f.get("sinal", 1))


def direcoes_padrao():
    """Cada direção aponta para UMA entrada do controle físico (botão, hat ou eixo)."""
    def stick(h, v):
        return {"esquerda": fonte_eixo(h, -1), "direita": fonte_eixo(h, 1),
                "cima": fonte_eixo(v, -1), "baixo": fonte_eixo(v, 1)}
    return {
        "dpad": {"cima": fonte_hat(0, 0, 1), "baixo": fonte_hat(0, 0, -1),
                 "esquerda": fonte_hat(0, -1, 0), "direita": fonte_hat(0, 1, 0)},
        "lstick": stick(0, 1),
        "rstick": stick(2, 3),
    }


def converter_direcoes_antigas(sc):
    """Converte o mapeamento antigo (hat/botões do D-pad + eixos X/Y + inverter)."""
    d = {g: {k: None for k in DIRECOES} for g in GRUPOS}
    hat, db = sc.get("dpad_hat"), sc.get("dpad_botoes") or {}
    if hat is not None:
        d["dpad"] = {"cima": fonte_hat(hat, 0, 1), "baixo": fonte_hat(hat, 0, -1),
                     "esquerda": fonte_hat(hat, -1, 0), "direita": fonte_hat(hat, 1, 0)}
    else:
        for k in DIRECOES:
            if db.get(k) is not None:
                d["dpad"][k] = fonte_botao(db[k])
    eixos, inv = sc.get("eixos") or {}, sc.get("inverter") or {}
    for g, p in (("lstick", "l"), ("rstick", "r")):
        ix, iy = eixos.get(p + "x"), eixos.get(p + "y")
        if ix is not None:
            s_ = -1 if inv.get(p + "x") else 1
            d[g]["esquerda"], d[g]["direita"] = fonte_eixo(ix, -s_), fonte_eixo(ix, s_)
        if iy is not None:
            s_ = -1 if inv.get(p + "y") else 1
            d[g]["cima"], d[g]["baixo"] = fonte_eixo(iy, -s_), fonte_eixo(iy, s_)
    return d


# Os botões usam nomes lógicos pela POSIÇÃO (igual nos dois tipos):
#   CROSS = botão de baixo (X no PS4 / A no Xbox)   CIRCLE = direita (Bola / B)
#   SQUARE = esquerda (Quadrado / X)                TRIANGLE = cima (Triângulo / Y)
#   L1/R1 = LB/RB   L2/R2 = LT/RT   SHARE = Back   OPTIONS = Start   PS = Guide
SLOT_PADRAO = {
    "nome": "Controle 1",
    "tipo": "ds4",              # "ds4" (PS4) ou "x360" (Xbox 360)
    "joystick": 0,              # índice do controle físico
    "zona_morta": 0.08,
    # "-1a1": gatilho repousa em -1 (padrão SDL) | "0a1": repousa em 0
    "faixa_gatilhos": "-1a1",
    # índice do botão físico -> nome lógico do botão
    "botoes": {
        "0": "CROSS", "1": "CIRCLE", "2": "SQUARE", "3": "TRIANGLE",
        "4": "L1", "5": "R1", "6": "L2", "7": "R2",
        "8": "SHARE", "9": "OPTIONS", "10": "L3", "11": "R3", "12": "PS",
    },
    # índice do eixo físico dos gatilhos analógicos (null = não usar)
    "eixos": {"l2": None, "r2": None},
    # D-pad e analógicos: direção por direção. Cada uma é uma "fonte":
    #   {"tipo": "botao", "indice": N}
    #   {"tipo": "hat",   "indice": H, "x": -1|0|1, "y": -1|0|1}
    #   {"tipo": "eixo",  "indice": A, "sinal": 1|-1, "repouso": 0.0}
    "direcoes": direcoes_padrao(),
    # Combinações: um botão do controle virtual acionado por 2+ botões físicos apertados juntos.
    #   {"START": [3, 5]}  -> apertar o botão 3 e o 5 ao mesmo tempo aciona o Start
    "combos": {},
    # imagens importadas/ajustadas, por modelo emulado: {"ds4": "custom_x", "x360": "custom_y"}
    # (o modelo que não está na lista usa a foto que vem com o programa)
    "imagens": {},
}
CONFIG_PADRAO = {
    "versao": 2,
    "frequencia_hz": 250,
    "ativar_ao_abrir": True,
    "controles": [SLOT_PADRAO],
}


def copiar(obj):
    return json.loads(json.dumps(obj))


def novo_slot(numero, tipo="ds4", joystick=0):
    sc = copiar(SLOT_PADRAO)
    sc["nome"] = "Controle %d" % numero
    sc["tipo"] = tipo
    sc["joystick"] = joystick
    return sc


def completar(cfg, padrao):
    """Preenche chaves que faltarem (sem recriar mapeamentos de 'botoes' removidos)."""
    for k, v in padrao.items():
        if k not in cfg:
            cfg[k] = copiar(v)
        elif isinstance(v, dict) and isinstance(cfg[k], dict) and k not in ("botoes", "direcoes"):
            completar(cfg[k], v)
    return cfg


def migrar(velho):
    """Converte a config da versão 1 (um controle só) para a versão 2."""
    sc = copiar(SLOT_PADRAO)
    for k in ("botoes", "eixos", "inverter", "dpad_hat", "dpad_botoes",
              "zona_morta", "faixa_gatilhos"):
        if k in velho:
            sc[k] = velho[k]
    sc["joystick"] = velho.get("indice_joystick", 0)
    return {"versao": 2, "frequencia_hz": velho.get("frequencia_hz", 250),
            "ativar_ao_abrir": velho.get("ativar_ao_abrir", True), "controles": [sc]}


PERFIL_PADRAO = "Padrão"


def normalizar_slot(sc):
    """Completa/converte a configuração de UM controle (versões antigas incluídas)."""
    if any(k in sc for k in ("dpad_hat", "dpad_botoes", "inverter")):
        sc["direcoes"] = converter_direcoes_antigas(sc)     # config da versão anterior
        for k in ("dpad_hat", "dpad_botoes", "inverter"):
            sc.pop(k, None)
        for k in ("lx", "ly", "rx", "ry"):
            (sc.get("eixos") or {}).pop(k, None)
    completar(sc, SLOT_PADRAO)
    if not isinstance(sc.get("direcoes"), dict):
        sc["direcoes"] = direcoes_padrao()
    for g in GRUPOS:
        if not isinstance(sc["direcoes"].get(g), dict):
            sc["direcoes"][g] = {k: None for k in DIRECOES}
        for k in DIRECOES:
            sc["direcoes"][g].setdefault(k, None)
    sc["tipo"] = {"xone": "xseries", "xbox": "x360"}.get(sc.get("tipo"), sc.get("tipo"))
    if sc.get("tipo") not in TIPOS:
        sc["tipo"] = "ds4"
    antiga = sc.pop("imagem", None)             # versão anterior: uma imagem só para o controle todo
    if not isinstance(sc.get("imagens"), dict):
        sc["imagens"] = {}
    if antiga:
        sc["imagens"].setdefault(sc["tipo"], antiga)


def _kernel32():
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                               ctypes.POINTER(wintypes.DWORD)]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    return ctypes, wintypes, k32, PROCESSENTRY32W


def _enumerar_processos():
    """Lista de (nome_em_minúsculas, pid) dos programas em execução."""
    out = []
    try:
        if os.name == "nt":
            ctypes, wintypes, k32, PE = _kernel32()
            snap = k32.CreateToolhelp32Snapshot(0x2, 0)       # TH32CS_SNAPPROCESS
            if snap and snap != ctypes.c_void_p(-1).value:
                e = PE()
                e.dwSize = ctypes.sizeof(e)
                ok = k32.Process32FirstW(snap, ctypes.byref(e))
                while ok:
                    out.append((e.szExeFile.lower(), e.th32ProcessID))
                    ok = k32.Process32NextW(snap, ctypes.byref(e))
                k32.CloseHandle(snap)
        else:                                                  # (só para testes fora do Windows)
            for pid in os.listdir("/proc"):
                if pid.isdigit():
                    try:
                        out.append((os.path.basename(os.readlink("/proc/%s/exe" % pid)).lower(), int(pid)))
                    except OSError:
                        pass
    except Exception:
        pass
    return out


def listar_processos():
    """Nomes (minúsculos) dos programas em execução, ex.: {'eldenring.exe', 'chrome.exe'}."""
    return {nome for nome, _ in _enumerar_processos()}


def caminho_do_programa(exe):
    """Caminho completo de um programa que está aberto agora (ou None)."""
    exe = exe.lower()
    for nome, pid in _enumerar_processos():
        if nome != exe:
            continue
        try:
            if os.name == "nt":
                ctypes, wintypes, k32, _ = _kernel32()
                h = k32.OpenProcess(0x1000, False, pid)         # PROCESS_QUERY_LIMITED_INFORMATION
                if h:
                    try:
                        buf = ctypes.create_unicode_buffer(1024)
                        n = wintypes.DWORD(1024)
                        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                            return buf.value
                    finally:
                        k32.CloseHandle(h)
            else:
                return os.readlink("/proc/%d/exe" % pid)
        except Exception:
            continue
    return None


def abrir_jogo(destino):
    """Abre um .exe ou um link (ex.: steam://rungameid/1245620). Devolve (ok, mensagem_de_erro)."""
    destino = (destino or "").strip().strip('"')
    if not destino:
        return False, "Nenhum caminho definido para abrir este jogo."
    try:
        if "://" in destino:                                    # link de launcher (Steam, Epic...)
            if hasattr(os, "startfile"):
                os.startfile(destino)
            else:
                import webbrowser
                webbrowser.open(destino)
            return True, ""
        if not os.path.exists(destino):
            return False, "Arquivo não encontrado:\n%s" % destino
        try:
            subprocess.Popen([destino], cwd=os.path.dirname(destino) or None, close_fds=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=(0x00000008 | 0x00000200) if os.name == "nt" else 0)
        except OSError as e:
            if getattr(e, "winerror", None) == 740 and hasattr(os, "startfile"):
                os.startfile(destino)                           # o jogo pede administrador: o Windows pergunta
            else:
                return False, str(e)
        return True, ""
    except Exception as e:
        return False, str(e)


def jogo_em_execucao(perfil, processos):
    """Primeiro programa vinculado a este perfil que está aberto agora (ou None)."""
    for j in perfil.get("jogos", []):
        if j.lower() in processos:
            return j
    return None


def escolher_perfil_automatico(cfg, processos, ignorar=None):
    """(nome_do_perfil, exe) do primeiro perfil cujo jogo está aberto, ou None."""
    for nome, pf in cfg["perfis"].items():
        if nome == ignorar:
            continue
        j = jogo_em_execucao(pf, processos)
        if j:
            return nome, j
    return None


def carregar_config():
    cfg = None
    if os.path.exists(ARQUIVO_CONFIG):
        try:
            with open(ARQUIVO_CONFIG, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = None
    if not isinstance(cfg, dict):
        cfg = copiar(CONFIG_PADRAO)
    elif "controles" not in cfg and "perfis" not in cfg:
        cfg = migrar(cfg)
    for k in ("versao", "frequencia_hz", "ativar_ao_abrir"):
        cfg.setdefault(k, CONFIG_PADRAO[k])
    # perfis: cada um guarda um conjunto completo de controles e os jogos que o ativam sozinho
    if not isinstance(cfg.get("perfis"), dict) or not cfg["perfis"]:
        if not cfg.get("controles"):
            cfg["controles"] = [novo_slot(1)]
        cfg["perfis"] = {PERFIL_PADRAO: {"jogos": [], "abrir": {}, "controles": cfg["controles"]}}
    for nome, pf in list(cfg["perfis"].items()):
        if not isinstance(pf, dict):
            pf = cfg["perfis"][nome] = {}
        if not isinstance(pf.get("jogos"), list):
            pf["jogos"] = []
        pf["jogos"] = [str(j).lower() for j in pf["jogos"]]
        ab = pf.get("abrir") if isinstance(pf.get("abrir"), dict) else {}
        pf["abrir"] = {str(k).lower(): str(v) for k, v in ab.items() if v}
        if not pf.get("controles"):
            pf["controles"] = [novo_slot(1)]
        for sc in pf["controles"]:
            normalizar_slot(sc)
    cfg.setdefault("perfil_automatico", True)
    if cfg.get("perfil") not in cfg["perfis"]:
        cfg["perfil"] = next(iter(cfg["perfis"]))
    cfg["controles"] = cfg["perfis"][cfg["perfil"]]["controles"]   # perfil em uso (mesma lista)
    salvar_config(cfg)
    return cfg


def salvar_config(cfg):
    dados = dict(cfg)
    if "perfis" in dados:
        dados.pop("controles", None)        # os controles ficam dentro de cada perfil
    try:
        with open(ARQUIVO_CONFIG, "w", encoding="utf-8") as f:
            json.dump(dados, f, indent=2, ensure_ascii=False)
    except OSError:
        pass


# ---------------------------------------------------------------- tipos de controle virtual
BOTOES_DS4 = {
    "CROSS": vg.DS4_BUTTONS.DS4_BUTTON_CROSS,
    "CIRCLE": vg.DS4_BUTTONS.DS4_BUTTON_CIRCLE,
    "SQUARE": vg.DS4_BUTTONS.DS4_BUTTON_SQUARE,
    "TRIANGLE": vg.DS4_BUTTONS.DS4_BUTTON_TRIANGLE,
    "L1": vg.DS4_BUTTONS.DS4_BUTTON_SHOULDER_LEFT,
    "R1": vg.DS4_BUTTONS.DS4_BUTTON_SHOULDER_RIGHT,
    "L2": vg.DS4_BUTTONS.DS4_BUTTON_TRIGGER_LEFT,
    "R2": vg.DS4_BUTTONS.DS4_BUTTON_TRIGGER_RIGHT,
    "SHARE": vg.DS4_BUTTONS.DS4_BUTTON_SHARE,
    "OPTIONS": vg.DS4_BUTTONS.DS4_BUTTON_OPTIONS,
    "L3": vg.DS4_BUTTONS.DS4_BUTTON_THUMB_LEFT,
    "R3": vg.DS4_BUTTONS.DS4_BUTTON_THUMB_RIGHT,
}
ESPECIAIS_DS4 = {
    "PS": vg.DS4_SPECIAL_BUTTONS.DS4_SPECIAL_BUTTON_PS,
    "TOUCHPAD": vg.DS4_SPECIAL_BUTTONS.DS4_SPECIAL_BUTTON_TOUCHPAD,
}
_D = vg.DS4_DPAD_DIRECTIONS
DPAD_DS4 = {
    (0, 1): _D.DS4_BUTTON_DPAD_NORTH,
    (1, 1): _D.DS4_BUTTON_DPAD_NORTHEAST,
    (1, 0): _D.DS4_BUTTON_DPAD_EAST,
    (1, -1): _D.DS4_BUTTON_DPAD_SOUTHEAST,
    (0, -1): _D.DS4_BUTTON_DPAD_SOUTH,
    (-1, -1): _D.DS4_BUTTON_DPAD_SOUTHWEST,
    (-1, 0): _D.DS4_BUTTON_DPAD_WEST,
    (-1, 1): _D.DS4_BUTTON_DPAD_NORTHWEST,
    (0, 0): _D.DS4_BUTTON_DPAD_NONE,
}

_X = vg.XUSB_BUTTON
BOTOES_X360 = {
    "CROSS": _X.XUSB_GAMEPAD_A,
    "CIRCLE": _X.XUSB_GAMEPAD_B,
    "SQUARE": _X.XUSB_GAMEPAD_X,
    "TRIANGLE": _X.XUSB_GAMEPAD_Y,
    "L1": _X.XUSB_GAMEPAD_LEFT_SHOULDER,
    "R1": _X.XUSB_GAMEPAD_RIGHT_SHOULDER,
    "SHARE": _X.XUSB_GAMEPAD_BACK,
    "OPTIONS": _X.XUSB_GAMEPAD_START,
    "L3": _X.XUSB_GAMEPAD_LEFT_THUMB,
    "R3": _X.XUSB_GAMEPAD_RIGHT_THUMB,
    "PS": _X.XUSB_GAMEPAD_GUIDE,
}
DPAD_X360 = {
    "cima": _X.XUSB_GAMEPAD_DPAD_UP,
    "baixo": _X.XUSB_GAMEPAD_DPAD_DOWN,
    "esquerda": _X.XUSB_GAMEPAD_DPAD_LEFT,
    "direita": _X.XUSB_GAMEPAD_DPAD_RIGHT,
}


def enviar_ds4(pad, est):
    ativos = est["botoes"]
    for nome, bit in BOTOES_DS4.items():
        if nome == "L2":
            on = est["l2"] > 0.5
        elif nome == "R2":
            on = est["r2"] > 0.5
        else:
            on = nome in ativos
        (pad.press_button if on else pad.release_button)(bit)
    for nome, bit in ESPECIAIS_DS4.items():
        (pad.press_special_button if nome in ativos else pad.release_special_button)(bit)
    pad.left_joystick_float(est["lx"], est["ly"])
    pad.right_joystick_float(est["rx"], est["ry"])
    pad.left_trigger_float(est["l2"])
    pad.right_trigger_float(est["r2"])
    pad.directional_pad(DPAD_DS4[est["dpad"]])
    pad.update()


def enviar_x360(pad, est):
    ativos = est["botoes"]
    for nome, bit in BOTOES_X360.items():
        (pad.press_button if nome in ativos else pad.release_button)(bit)
    x, y = est["dpad"]
    ligados = {"cima": y > 0, "baixo": y < 0, "esquerda": x < 0, "direita": x > 0}
    for chave, bit in DPAD_X360.items():
        (pad.press_button if ligados[chave] else pad.release_button)(bit)
    # XInput: Y positivo = para cima (o oposto do que o controle físico entrega)
    pad.left_joystick_float(est["lx"], -est["ly"])
    pad.right_joystick_float(est["rx"], -est["ry"])
    pad.left_trigger_float(est["l2"])
    pad.right_trigger_float(est["r2"])
    pad.update()


ROTULOS_DS4 = {
    "CROSS": "X (Cross)", "CIRCLE": "Bola (Circle)", "SQUARE": "Quadrado (Square)",
    "TRIANGLE": "Triângulo (Triangle)", "L1": "L1", "R1": "R1", "L2": "L2", "R2": "R2",
    "SHARE": "Share", "OPTIONS": "Options", "PS": "Botão PS", "TOUCHPAD": "Touchpad (clique)",
    "L3": "L3", "R3": "R3",
}
ROTULOS_PS5 = dict(ROTULOS_DS4, SHARE="Create")
ROTULOS_PS3 = dict(ROTULOS_DS4, SHARE="Select", OPTIONS="Start")
ROTULOS_PS2 = dict(ROTULOS_PS3)
ROTULOS_X360 = {
    "CROSS": "A", "CIRCLE": "B", "SQUARE": "X", "TRIANGLE": "Y",
    "L1": "LB", "R1": "RB", "L2": "LT", "R2": "RT",
    "SHARE": "Back", "OPTIONS": "Start", "PS": "Guide (botão Xbox)",
    "L3": "L3", "R3": "R3",
}
ROTULOS_XSERIES = dict(ROTULOS_X360, SHARE="View", OPTIONS="Menu", PS="Botão Xbox")

# Os dois "tipos reais" que o driver ViGEmBus consegue criar no Windows:
FAMILIAS = {
    "ds4": {"nome": "DualShock 4", "criar": lambda: vg.VDS4Gamepad(), "enviar": enviar_ds4},
    "x360": {"nome": "Xbox 360 (XInput)", "criar": lambda: vg.VX360Gamepad(), "enviar": enviar_x360},
}

# Perfis: cada console tem desenho, nomes de botões e regras próprias, mas usa uma das
# famílias acima. "sem" = botões que esse console não tem (são ignorados).
# Para criar um perfil novo: adicione aqui e um método _desenhar_<desenho> na interface.
TIPOS = {
    "ps2": {"nome": "PlayStation 2 (DualShock 2)", "curto": "PS2", "familia": "ds4",
            "rotulos": ROTULOS_PS2, "sem": {"PS", "TOUCHPAD"}, "desenho": "ps2"},
    "ps3": {"nome": "PlayStation 3 (DualShock 3)", "curto": "PS3", "familia": "ds4",
            "rotulos": ROTULOS_PS3, "sem": {"TOUCHPAD"}, "desenho": "ps3"},
    "ds4": {"nome": "PlayStation 4 (DualShock 4)", "curto": "PS4", "familia": "ds4",
            "rotulos": ROTULOS_DS4, "sem": set(), "desenho": "ds4"},
    "ps5": {"nome": "PlayStation 5 (DualSense)", "curto": "PS5", "familia": "ds4",
            "rotulos": ROTULOS_PS5, "sem": set(), "desenho": "ps5"},
    "x360": {"nome": "Xbox 360", "curto": "Xbox 360", "familia": "x360",
             "rotulos": ROTULOS_X360, "sem": {"TOUCHPAD"}, "desenho": "x360"},
    "xseries": {"nome": "Xbox Series X", "curto": "Series X", "familia": "x360",
                "rotulos": ROTULOS_XSERIES, "sem": {"TOUCHPAD"}, "desenho": "xseries"},
}


def familia_de(sc):
    return TIPOS.get(sc.get("tipo"), TIPOS["ds4"])["familia"]


# ---------------------------------------------------------------- leitura do controle físico
def zona_morta(valor, limite):
    if abs(valor) < limite:
        return 0.0
    sinal = 1.0 if valor > 0 else -1.0
    return sinal * (abs(valor) - limite) / (1.0 - limite)


def valor_gatilho(joy, indice, sc):
    """Valor 0..1 de um gatilho analógico, ou None se não houver eixo mapeado."""
    if indice is None or indice >= joy.get_numaxes():
        return None
    v = joy.get_axis(indice)
    if sc["faixa_gatilhos"] != "0a1":
        v = (v + 1.0) / 2.0
    return max(0.0, min(1.0, v))


def valor_fonte(joy, f, zm=0.0):
    """Quanto (0..1) a entrada física dessa direção está acionada."""
    if not f:
        return 0.0
    try:
        t, i = f["tipo"], int(f["indice"])
        if t == "botao":
            return 1.0 if i < joy.get_numbuttons() and joy.get_button(i) else 0.0
        if t == "hat":
            if i >= joy.get_numhats():
                return 0.0
            hx, hy = joy.get_hat(i)
            fx, fy = f.get("x", 0), f.get("y", 0)
            return 1.0 if (fx and hx == fx) or (fy and hy == fy) else 0.0
        if t == "eixo":
            if i >= joy.get_numaxes():
                return 0.0
            sinal, rep = f.get("sinal", 1), f.get("repouso", 0.0)
            v = (joy.get_axis(i) - rep) * sinal / max(0.2, 1.0 - rep * sinal)
            return zona_morta(max(0.0, min(1.0, v)), zm)
    except (KeyError, TypeError, ValueError):
        pass
    return 0.0


def ler_direcoes(joy, sc, suprimir=()):
    zm, dirs = sc["zona_morta"], sc["direcoes"]

    def val(f):
        if f and suprimir and chave_fonte(f) in suprimir:
            return 0.0                      # essa entrada está sendo usada por um combo agora
        return valor_fonte(joy, f, zm)
    return {g: {k: val(dirs.get(g, {}).get(k)) for k in DIRECOES} for g in GRUPOS}


def ler_estado(joy, sc):
    """Estado do controle físico já traduzido para nomes lógicos."""
    botoes = {int(k): v.upper() for k, v in sc["botoes"].items()}
    nb = joy.get_numbuttons()
    suprimir, extras = set(), set()
    zm = sc["zona_morta"]
    for nome, lista in (sc.get("combos") or {}).items():
        fontes = fontes_combo(lista)
        if len(fontes) >= 2 and all(valor_fonte(joy, f, zm) > 0.5 for f in fontes):
            extras.add(nome.upper())
            suprimir.update(chave_fonte(f) for f in fontes)
    ativos = {nome for i, nome in botoes.items()
              if i < nb and ("botao", i) not in suprimir and joy.get_button(i)} | extras
    ativos -= TIPOS.get(sc.get("tipo"), TIPOS["ds4"])["sem"]
    eixos = sc["eixos"]
    dv = ler_direcoes(joy, sc, suprimir)
    d = dv["dpad"]
    est = {"botoes": ativos, "dirs": dv,
           "dpad": (int(d["direita"] > 0.5) - int(d["esquerda"] > 0.5),
                    int(d["cima"] > 0.5) - int(d["baixo"] > 0.5))}
    # analógicos: y positivo = para baixo (convenção do pygame; o envio ao Xbox inverte)
    for p, g in (("l", "lstick"), ("r", "rstick")):
        a = dv[g]
        est[p + "x"] = max(-1.0, min(1.0, a["direita"] - a["esquerda"]))
        est[p + "y"] = max(-1.0, min(1.0, a["baixo"] - a["cima"]))
    for k in ("l2", "r2"):
        v = valor_gatilho(joy, eixos.get(k), sc)
        if v is not None and any(c[0] == "eixo" and c[1] == eixos.get(k) for c in suprimir):
            v = 0.0                          # gatilho analógico usado por um combo
        est[k] = v if v is not None else (1.0 if k.upper() in ativos else 0.0)
    return est


# ---------------------------------------------------------------- um controle (slot)
class Slot:
    """Um controle físico -> um controle virtual (do tipo escolhido)."""

    def __init__(self, sc, uid, saida):
        self.sc = sc
        self.uid = uid
        self.saida = saida
        self.ativo = False
        self.remover = False
        self.joy = None
        self.virtual = None
        self.tipo_virtual = None
        self.captura = None
        self.base = None
        self.excluir = set()
        self._ultima_busca = 0.0
        self._ultimo_vivo = 0.0
        self._ultimo_visual = 0.0

    def emitir(self, *msg):
        self.saida((msg[0], self.uid) + msg[1:])

    # --- controle físico
    def abrir_joystick(self):
        agora = time.time()
        if agora - self._ultima_busca < 1.0:
            return
        self._ultima_busca = agora
        idx = self.sc["joystick"]
        if pygame.joystick.get_count() > idx:
            self.joy = pygame.joystick.Joystick(idx)
            self.emitir("status", "%s  (%d botões, %d eixos, %d hats)" % (
                self.joy.get_name(), self.joy.get_numbuttons(),
                self.joy.get_numaxes(), self.joy.get_numhats()))
        else:
            self.emitir("status", None)

    def processar_eventos(self, eventos):
        for ev in eventos:
            if ev.type == pygame.JOYDEVICEREMOVED and self.joy is not None:
                try:
                    iid = self.joy.get_instance_id()
                except Exception:
                    iid = None
                if iid is None or getattr(ev, "instance_id", None) == iid:
                    self.joy = None
                    self.emitir("status", None)

    def trocar_config(self, sc):
        """Passa a usar outra configuração SEM desligar o controle virtual (se o tipo for o mesmo).
        Para o jogo, é o mesmo controle de sempre: só o mapeamento muda por baixo."""
        mudou_fisico = sc.get("joystick") != self.sc.get("joystick")
        self.captura = None
        self.sc = sc
        if mudou_fisico:
            self.joy = None
            self._ultima_busca = 0.0

    def reemitir(self):
        """Reenvia o estado atual para um painel novo que acabou de assumir este slot."""
        if self.joy is not None:
            try:
                self.emitir("status", "%s  (%d botões, %d eixos, %d hats)" % (
                    self.joy.get_name(), self.joy.get_numbuttons(),
                    self.joy.get_numaxes(), self.joy.get_numhats()))
            except Exception:
                pass
        else:
            self.emitir("status", None)
        self.emitir("emulacao", self.virtual is not None)

    # --- controle virtual
    def ligar_virtual(self):
        familia = familia_de(self.sc)
        try:
            self.virtual = FAMILIAS[familia]["criar"]()
            self.tipo_virtual = familia
            self.emitir("emulacao", True)
        except Exception as e:  # driver ausente, etc.
            self.virtual = None
            self.ativo = False
            self.emitir("emulacao", False)
            self.emitir("erro", "Não foi possível criar o controle virtual.\n"
                                "O driver ViGEmBus está instalado?\n\n(%s)" % e)

    def desligar_virtual(self):
        if self.virtual is not None:
            try:
                self.virtual.reset()
                self.virtual.update()
            except Exception:
                pass
            self.virtual = None
            self.emitir("emulacao", False)

    # --- captura ("aperte o botão que quer mapear")
    def iniciar_captura(self, tipo, chave, excluir=(), novo_repouso=True):
        joy = self.joy
        if joy is None:
            return False
        self.excluir = set(excluir)
        agora = {
            "botoes": [bool(joy.get_button(i)) for i in range(joy.get_numbuttons())],
            "eixos": [joy.get_axis(i) for i in range(joy.get_numaxes())],
            "hats": [tuple(joy.get_hat(i)) for i in range(joy.get_numhats())],
        }
        if tipo == "direcao":
            # Em sequência (cima, baixo, ...) a posição de repouso é a do 1º passo; cada
            # passo só começa a valer depois que o controle voltou ao repouso.
            if novo_repouso or getattr(self, "repouso", None) is None:
                self.repouso = agora
            self.base = {k: list(v) for k, v in self.repouso.items()}
            self.liberado = False
        else:
            self.base = agora
        self._combo = None
        self.captura = (tipo, chave)
        return True

    def cancelar_captura(self):
        self.captura = None

    def _ocioso(self, joy):
        b = self.base
        for i in range(min(joy.get_numbuttons(), len(b["botoes"]))):
            if bool(joy.get_button(i)) != b["botoes"][i]:
                return False
        for i in range(min(joy.get_numhats(), len(b["hats"]))):
            if tuple(joy.get_hat(i)) != b["hats"][i]:
                return False
        for i in range(min(joy.get_numaxes(), len(b["eixos"]))):
            if abs(joy.get_axis(i) - b["eixos"][i]) > 0.3:
                return False
        return True

    def _capturar_fonte(self, joy):
        """Descobre qual entrada física (botão, hat ou eixo) foi acionada."""
        b = self.base
        for i in range(min(joy.get_numbuttons(), len(b["botoes"]))):
            if joy.get_button(i) and not b["botoes"][i]:
                return fonte_botao(i)
        for i in range(min(joy.get_numhats(), len(b["hats"]))):
            hx, hy = joy.get_hat(i)
            if (hx, hy) != b["hats"][i] and (hx == 0) != (hy == 0):   # direção reta, sem diagonal
                return fonte_hat(i, hx, hy)
        melhor, maior = None, 0.6
        for i in range(min(joy.get_numaxes(), len(b["eixos"]))):
            d = abs(joy.get_axis(i) - b["eixos"][i])
            if d > maior:
                melhor, maior = i, d
        if melhor is not None:
            rep = b["eixos"][melhor]
            sinal = 1 if joy.get_axis(melhor) - rep > 0 else -1
            return fonte_eixo(melhor, sinal, round(rep, 2) if abs(rep) > 0.3 else 0.0)
        return None

    def _fontes_acionadas(self, joy):
        """Todas as entradas físicas acionadas agora em relação ao repouso da captura."""
        b, out = self.base, []
        for i in range(min(joy.get_numbuttons(), len(b["botoes"]))):
            if joy.get_button(i) and not b["botoes"][i]:
                out.append(fonte_botao(i))
        for i in range(min(joy.get_numhats(), len(b["hats"]))):
            hx, hy = joy.get_hat(i)
            bx, by = b["hats"][i]
            if hx and hx != bx:
                out.append(fonte_hat(i, hx, 0))
            if hy and hy != by:
                out.append(fonte_hat(i, 0, hy))
        for i in range(min(joy.get_numaxes(), len(b["eixos"]))):
            d = joy.get_axis(i) - b["eixos"][i]
            if abs(d) > 0.6:
                rep = b["eixos"][i]
                out.append(fonte_eixo(i, 1 if d > 0 else -1, round(rep, 2) if abs(rep) > 0.3 else 0.0))
        return out

    def verificar_captura(self, joy):
        tipo, chave = self.captura
        achado = None
        if tipo == "direcao":
            if not self.liberado:
                self.liberado = self._ocioso(joy)
            else:
                achado = self._capturar_fonte(joy)
        elif tipo == "botao":
            atual = [bool(joy.get_button(i)) for i in range(joy.get_numbuttons())]
            for i, v in enumerate(atual):
                if v and i < len(self.base["botoes"]) and not self.base["botoes"][i]:
                    achado = i
                    break
            self.base["botoes"] = atual
        elif tipo == "combo":
            # espera 2+ entradas NOVAS (botão, direção do D-pad, gatilho/eixo) acionadas
            # juntas e estáveis por ~0,35 s
            seg = {chave_fonte(f): f for f in self._fontes_acionadas(joy)}
            if len(seg) < 2 or len(seg) > 4:
                self._combo = None
            elif self._combo is None or self._combo[0] != set(seg):
                self._combo = (set(seg), time.time())
            elif time.time() - self._combo[1] >= 0.35:
                achado = [seg[k] for k in sorted(seg, key=str)]
        elif tipo == "eixo":
            for i in range(joy.get_numaxes()):
                if i in self.excluir:
                    continue
                if i < len(self.base["eixos"]) and abs(joy.get_axis(i) - self.base["eixos"][i]) > 0.6:
                    achado = i
                    break
        if achado is not None:
            self.captura = None
            self.emitir("capturado", tipo, chave, achado)

    # --- teste ao vivo
    def ao_vivo(self, joy, est):
        agora = time.time()
        if agora - self._ultimo_visual >= 0.04:
            self._ultimo_visual = agora
            self.emitir("visual", est)
        if agora - self._ultimo_vivo < 0.1:
            return
        self._ultimo_vivo = agora
        b = [str(i) for i in range(joy.get_numbuttons()) if joy.get_button(i)]
        e = ["%d:%+.2f" % (i, joy.get_axis(i)) for i in range(joy.get_numaxes())
             if abs(joy.get_axis(i)) > 0.2]
        h = ["%d:%s" % (i, joy.get_hat(i)) for i in range(joy.get_numhats())
             if joy.get_hat(i) != (0, 0)]
        self.emitir("ao_vivo", "Botões: %s\nEixos: %s\nHat: %s" % (
            " ".join(b) or "-", "  ".join(e) or "-", "  ".join(h) or "-"))

    # --- um ciclo de leitura/escrita
    def ciclo(self):
        sc = self.sc
        if not self.ativo or (self.virtual is not None and self.tipo_virtual != familia_de(sc)):
            self.desligar_virtual()
        if self.joy is None:
            if self.virtual is not None:   # controle físico saiu: solta tudo
                self.virtual.reset()
                self.virtual.update()
            self.abrir_joystick()
            return
        joy = self.joy
        if self.captura:
            self.verificar_captura(joy)
        est = ler_estado(joy, sc)
        if self.ativo:
            if self.virtual is None:
                self.ligar_virtual()
            if self.virtual is not None:
                FAMILIAS[self.tipo_virtual]["enviar"](self.virtual, est)
        self.ao_vivo(joy, est)


# ---------------------------------------------------------------- motor (thread)
class Motor(threading.Thread):
    """Executa todos os slots em segundo plano."""

    def __init__(self, cfg, fila):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.fila = fila
        self.slots = {}
        self.parar = False
        self._proximo_uid = 1
        self._lista_suja = True

    def emitir(self, msg):
        try:
            self.fila.put_nowait(msg)
        except queue.Full:
            pass

    def adicionar_slot(self, sc, ativo):
        uid = self._proximo_uid
        self._proximo_uid += 1
        slot = Slot(sc, uid, self.emitir)
        slot.ativo = ativo
        self.slots[uid] = slot
        return slot

    def remover_slot(self, uid):
        slot = self.slots.get(uid)
        if slot:
            slot.remover = True

    def publicar_dispositivos(self):
        self._lista_suja = False
        lista = []
        for i in range(pygame.joystick.get_count()):
            try:
                lista.append((i, pygame.joystick.Joystick(i).get_name()))
            except Exception:
                pass
        self.emitir(("dispositivos", lista))

    def run(self):
        pygame.init()
        pygame.joystick.init()
        try:
            while not self.parar:
                inicio = time.perf_counter()
                try:
                    eventos = pygame.event.get()
                    for ev in eventos:
                        if ev.type in (pygame.JOYDEVICEADDED, pygame.JOYDEVICEREMOVED):
                            self._lista_suja = True
                    if self._lista_suja:
                        self.publicar_dispositivos()
                    for uid, slot in list(self.slots.items()):
                        if slot.remover:
                            slot.desligar_virtual()
                            self.slots.pop(uid, None)
                            continue
                        try:
                            slot.processar_eventos(eventos)
                            slot.ciclo()
                        except Exception as e:
                            slot.joy = None
                            slot.emitir("status", None)
                            slot.emitir("aviso", "Erro lendo o controle: %s" % e)
                except Exception:
                    time.sleep(0.2)
                restante = 1.0 / max(1, self.cfg["frequencia_hz"]) - (time.perf_counter() - inicio)
                time.sleep(max(restante, 0.001))
        finally:
            for slot in list(self.slots.values()):
                slot.desligar_virtual()


# ---------------------------------------------------------------- silhuetas dos controles
def _catmull(pts, passos=8):
    """Curva suave FECHADA que passa pelos pontos (Catmull-Rom) -> lista plana x,y,x,y..."""
    n = len(pts)
    out = []
    for i in range(n):
        p0, p1, p2, p3 = pts[i - 1], pts[i], pts[(i + 1) % n], pts[(i + 2) % n]
        for k in range(passos):
            t = k / passos
            t2, t3 = t * t, t * t * t
            for j in (0, 1):
                out.append(0.5 * (2 * p1[j] + (p2[j] - p0[j]) * t
                                  + (2 * p0[j] - 5 * p1[j] + 4 * p2[j] - p3[j]) * t2
                                  + (3 * p1[j] - p0[j] - 3 * p2[j] + p3[j]) * t3))
    return out


def _curva_aberta(pts, passos=8):
    """Curva suave ABERTA (para linhas decorativas)."""
    ext = [pts[0]] + list(pts) + [pts[-1]]
    out = []
    for i in range(1, len(ext) - 2):
        p0, p1, p2, p3 = ext[i - 1], ext[i], ext[i + 1], ext[i + 2]
        for k in range(passos):
            t = k / passos
            t2, t3 = t * t, t * t * t
            for j in (0, 1):
                out.append(0.5 * (2 * p1[j] + (p2[j] - p0[j]) * t
                                  + (2 * p0[j] - 5 * p1[j] + 4 * p2[j] - p3[j]) * t2
                                  + (3 * p1[j] - p0[j] - 3 * p2[j] + p3[j]) * t3))
    out.extend(ext[-1])
    return out


def _espelhar(meia, cx=360):
    """Metade esquerda (do topo ao fundo, no centro) -> contorno completo."""
    return list(meia) + [(2 * cx - x, y) for x, y in reversed(meia) if x != cx]


def _esp(pts, cx=360):
    return [(2 * cx - x, y) for x, y in pts]


def _ponto_em_poligono(x, y, pts):
    dentro = False
    j = len(pts) - 1
    for i in range(len(pts)):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-9) + xi:
            dentro = not dentro
        j = i
    return dentro


def caminho_asset(nome):
    """Procura a imagem em: (1) %APPDATA%\\ControlePS4\\assets (suas imagens),
    (2) pasta 'assets' ao lado do programa instalado, (3) ao lado do .py."""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    candidatos = [os.path.join(PASTA, "assets", nome),          # pasta do usuário
                  os.path.join(base, "assets", nome)]           # pasta instalada
    for c in candidatos:
        if os.path.exists(c):
            return c
    return candidatos[-1]


def _encolher(flat, fator, centro=(360, 235)):
    return [centro[i % 2] + (v - centro[i % 2]) * fator for i, v in enumerate(flat)]


def _rr(x1, y1, x2, y2, r):
    """Pontos de um retângulo arredondado (para suavizar com _catmull)."""
    return [(x1 + r, y1), (x2 - r, y1), (x2, y1 + r), (x2, y2 - r),
            (x2 - r, y2), (x1 + r, y2), (x1, y2 - r), (x1, y1 + r)]


# Cada perfil é descrito em unidades próprias ("bbox" = caixa do controle); a interface
# converte tudo para o tamanho da tela. O PS2 foi medido sobre uma foto real do controle.
# Os demais usam proporções e posições de referência: se você tiver uma foto de cima de
# algum deles, dá para medir igual ao PS2 e ficar exato.

# contorno do DualShock 2 (extraído da foto, simétrico)
PS2_CONTORNO = [(50, 91), (39, 139), (27, 235), (24, 244), (24, 253), (27, 265), (37, 282), (47, 291), (55, 295), (66, 298), (78, 298), (95, 293), (100, 290), (110, 280), (142, 226), (149, 226), (158, 233), (169, 238), (177, 240), (192, 239), (203, 236), (214, 230), (225, 218), (230, 207), (234, 205), (269, 206), (275, 218), (286, 230), (297, 236), (313, 240), (323, 240), (331, 238), (342, 233), (351, 226), (358, 226), (390, 280), (400, 290), (414, 296), (422, 298), (434, 298), (453, 291), (463, 282), (473, 265), (476, 253), (476, 244), (473, 235), (461, 139), (452, 96), (439, 72), (422, 57), (415, 30), (405, 20), (399, 17), (379, 15), (360, 19), (345, 39), (344, 58), (239, 59), (155, 58), (154, 37), (140, 19), (121, 15), (105, 16), (95, 20), (85, 30), (78, 57), (61, 72)]
_CX2 = 250.5
_PS2_L2 = [(86, 37), (90, 22), (100, 16), (133, 16), (146, 23), (150, 37)]
_PS2_L1 = [(84, 53), (86, 40), (150, 40), (154, 53)]
_PS2_LEG = "#8d929b"
_PS2_DESENHO = {
    "bbox": (24, 15, 453, 284), "corpo": PS2_CONTORNO,
    "cor": "#1b1c20", "realce": "#222428", "claro": False,
    "placas": [(_rr(60, 66, 172, 166, 22), "#25272c", "#3a3c42"),
               (_rr(329, 66, 441, 166, 22), "#25272c", "#3a3c42")],
    "decor": [("texto", 250.5, 81, "SONY", 17, "#9a9fa8", True),
              ("texto", 250.5, 121, "PlayStation", 9, _PS2_LEG, False),
              ("ret", 239, 153, 257, 165, "#33353a"), ("ret", 239, 176, 257, 183, "#b8322a")],
    "decor2": [("texto", 209, 133, "SELECT", 9, _PS2_LEG, False),
               ("texto", 292, 133, "START", 9, _PS2_LEG, False),
               ("texto", 250.5, 146, "ANALOG", 9, _PS2_LEG, False)],
    "poligonos": [("L2", _PS2_L2, "L2", 9), ("L1", _PS2_L1, "L1", 9),
                  ("R2", _esp(_PS2_L2, _CX2), "R2", 9), ("R1", _esp(_PS2_L1, _CX2), "R1", 9)],
    "dpad": {"x": 115, "y": 116, "arm": 36, "esp": 25, "rec": 0, "baixo": 58},
    "faces": {"x": 386, "y": 115, "dx": 37, "dy": 35, "r": 16, "rec": 0, "estilo": "sony"},
    "sticks": {"L": (181, 183), "R": (320, 183), "cap": 30, "base": 44},
    "pequenos": [{"nome": "SHARE", "forma": "ret", "x": 207, "y": 117, "w": 21, "h": 12},
                 {"nome": "OPTIONS", "forma": "ret", "x": 293, "y": 117, "w": 21, "h": 12}],
}
_PS3_DESENHO = dict(_PS2_DESENHO, cor="#16171a", realce="#1e2024",
            decor=[("texto", 250.5, 82, "SIXAXIS", 11, "#9a9fa8", True)],
            decor2=[("texto", 209, 133, "SELECT", 9, _PS2_LEG, False),
                    ("texto", 292, 133, "START", 9, _PS2_LEG, False)],
            pequenos=_PS2_DESENHO["pequenos"] + [
                {"nome": "PS", "forma": "circ", "x": 250.5, "y": 150, "r": 13, "texto": "PS",
                 "cor": "#c9cdd6"}])

# PS2: UMA imagem com as duas vistas (traseira em cima, frontal embaixo), como a foto
# original do controle genérico. Medidas em pixels da imagem composta (assets/ps2.png).
# Na vista traseira o lado ESQUERDO da foto é o lado DIREITO do controle (a letra "R"
# impressa no corpo confirma): por isso R1/R2 ficam à esquerda e L1/L2 à direita.
_PS2 = {
    "bbox": (0, 0, 568, 660), "foto": "ps2.png", "claro": False,
    "canvas_w": 720, "canvas_h": 560, "area": (60, 18, 600, 520),
    "alternativa": _PS2_DESENHO,
    "badges": {"R1": (-42, 195), "R2": (-66, 262), "L1": (612, 195), "L2": (634, 262),
               "DPAD": (82, 539), "TRIANGLE": (528, 378), "CIRCLE": (582, 452),
               "CROSS": (459, 532), "SQUARE": (386, 411),
               "LSTICK": (165, 626), "RSTICK": (395, 626),
               "SHARE": (226, 428), "OPTIONS": (334, 428)},
    "poligonos": [
        ("R1", [(42, 174), (54, 169), (122, 169), (130, 179), (128, 211), (120, 219), (48, 219), (42, 209)], "R1", 9),
        ("R2", [(52, 237), (62, 230), (127, 230), (136, 243), (134, 279), (126, 287), (58, 287), (52, 277)], "R2", 9),
        ("L1", [(440, 171), (450, 166), (522, 166), (530, 176), (528, 207), (520, 216), (446, 216), (440, 207)], "L1", 9),
        ("L2", [(438, 237), (448, 230), (512, 230), (521, 243), (519, 279), (511, 287), (444, 287), (438, 277)], "L2", 9)],
    "dpad": {"x": 102, "y": 456, "arm": 47, "esp": 27, "rec": 0, "baixo": 70},
    "faces": {"x": 457, "y": 452, "dx": 50, "dy": 46, "r": 22, "rec": 0, "estilo": "sony"},
    "sticks": {"L": (191, 550), "R": (371, 550), "cap": 40, "base": 58},
    "pequenos": [{"nome": "SHARE", "forma": "ret", "x": 226, "y": 455, "w": 32, "h": 21},
                 {"nome": "OPTIONS", "forma": "ret", "x": 334, "y": 454, "w": 40, "h": 26}],
}

# PS3 (DualShock 3): mesma ideia do PS2 - uma imagem com as duas vistas (assets/ps3.png).
# Na vista traseira o lado esquerdo da foto é o lado direito do controle (letra "R").
_PS3 = {
    "bbox": (0, 0, 739, 833), "foto": "ps3.png", "claro": False,
    "canvas_w": 720, "canvas_h": 560, "area": (60, 18, 600, 520),
    "alternativa": _PS3_DESENHO,
    "badges": {"R1": (-44, 215), "R2": (-72, 310), "L1": (783, 217), "L2": (811, 312),
               "DPAD": (135, 690), "TRIANGLE": (690, 500), "CIRCLE": (715, 572),
               "CROSS": (580, 676), "SQUARE": (480, 520),
               "LSTICK": (230, 766), "RSTICK": (520, 766),
               "SHARE": (305, 594), "OPTIONS": (433, 594), "PS": (370, 646)},
    "poligonos": [
        ("R1", [(61, 190), (73, 188), (157, 188), (165, 198), (165, 232), (157, 241), (65, 241), (57, 232)], "R1", 9),
        ("R2", [(67, 272), (79, 268), (161, 268), (169, 280), (169, 340), (159, 351), (73, 351), (62, 340)], "R2", 9),
        ("L1", [(582, 192), (594, 190), (677, 190), (685, 200), (685, 236), (677, 244), (586, 244), (578, 234)], "L1", 9),
        ("L2", [(579, 274), (591, 270), (679, 270), (687, 282), (687, 342), (677, 354), (585, 354), (573, 342)], "L2", 9)],
    "dpad": {"x": 156, "y": 569, "arm": 56, "esp": 38, "rec": 0, "baixo": 90},
    "faces": {"x": 580, "y": 572, "dx": 60, "dy": 55, "r": 27, "rec": 0, "estilo": "sony"},
    "sticks": {"L": (270, 676), "R": (478, 676), "cap": 47, "base": 72},
    "pequenos": [{"nome": "SHARE", "forma": "ret", "x": 305, "y": 570, "w": 31, "h": 20},
                 {"nome": "OPTIONS", "forma": "ret", "x": 433, "y": 570, "w": 39, "h": 24},
                 {"nome": "PS", "forma": "circ", "x": 370, "y": 609, "r": 21, "texto": "PS",
                  "cor": "#c9cdd6"}],
}

# ombros/gatilhos no estilo DualShock 4 / DualSense (lado direito = espelho em x=500)
_L2_DS = [(125, 64), (135, 28), (180, 6), (255, 0), (325, 14), (338, 62), (245, 72)]
_L1_DS = [(112, 108), (124, 80), (175, 68), (290, 62), (345, 72), (345, 92), (290, 88),
          (190, 96), (150, 116)]
_OMBROS_DS = [("L2", _L2_DS, "L2", 22), ("L1", _L1_DS, "L1", 22),
              ("R2", _esp(_L2_DS, 500), "R2", 22), ("R1", _esp(_L1_DS, 500), "R1", 22)]
_DS4_DESENHO = {
    "bbox": (0, 0, 1000, 640),
    "meia": [(500, 80), (420, 78), (340, 72), (265, 68), (200, 80), (150, 112), (105, 168),
             (70, 248), (45, 350), (28, 450), (22, 530), (33, 590), (72, 626), (125, 618),
             (168, 578), (205, 530), (255, 496), (335, 480), (420, 478), (500, 480)],
    "cor": "#2a2d34", "realce": "#32363f", "claro": False,
    "decor": [("ret", 400, 72, 600, 83, "#3b82f6")],            # barra de luz
    "decor2": [("texto", 296, 258, "SHARE", 14, "#7a7f8a", False),
               ("texto", 704, 258, "OPTIONS", 14, "#7a7f8a", False)],
    "poligonos": [("TOUCHPAD", [(368, 122), (632, 122), (656, 134), (668, 284), (656, 298), (344, 298), (332, 284), (344, 134)], "TOUCHPAD", 18)]
                 + _OMBROS_DS,
    "dpad": {"x": 190, "y": 258, "arm": 54, "esp": 40, "rec": 78},
    "faces": {"x": 810, "y": 258, "dx": 62, "dy": 62, "r": 34, "rec": 92, "estilo": "sony"},
    "sticks": {"L": (352, 405), "R": (648, 405), "cap": 52, "base": 68},
    "pequenos": [{"nome": "SHARE", "forma": "ret", "x": 296, "y": 208, "w": 34, "h": 70},
                 {"nome": "OPTIONS", "forma": "ret", "x": 704, "y": 208, "w": 34, "h": 70},
                 {"nome": "PS", "forma": "circ", "x": 500, "y": 436, "r": 24, "texto": "PS",
                  "cor": "#c9cdd6"}],
}
# PS4 (DualShock 4): imagem única com as duas vistas (assets/ds4.png). Na vista traseira
# o lado esquerdo da foto é o lado direito do controle (R1/R2 impressos à esquerda).
_DS4 = {
    "bbox": (0, 0, 811, 864), "foto": "ds4.png", "claro": False,
    "canvas_w": 720, "canvas_h": 560, "area": (60, 18, 600, 520),
    "alternativa": _DS4_DESENHO,
    "badges": {"R1": (-45, 170), "R2": (-75, 252), "L1": (856, 170), "L2": (886, 252),
               "DPAD": (125, 606), "TRIANGLE": (735, 395), "CIRCLE": (790, 522),
               "CROSS": (659, 602), "SQUARE": (548, 452),
               "LSTICK": (235, 702), "RSTICK": (575, 702),
               "SHARE": (185, 370), "OPTIONS": (610, 370), "TOUCHPAD": (406, 500),
               "PS": (404, 647)},
    "poligonos": [
        ("R1", [(74, 169), (82, 153), (100, 145), (172, 145), (184, 153), (190, 169), (189, 196), (74, 196)], "R1", 9),
        ("R2", [(74, 200), (189, 200), (191, 229), (183, 264), (171, 297), (160, 312), (128, 312), (118, 297), (94, 264), (78, 229)], "R2", 9),
        ("L1", [(736, 169), (728, 153), (710, 145), (638, 145), (626, 153), (620, 169), (621, 196), (736, 196)], "L1", 9),
        ("L2", [(736, 200), (621, 200), (619, 229), (627, 264), (639, 297), (650, 312), (682, 312), (692, 297), (716, 264), (732, 229)], "L2", 9),
        ("TOUCHPAD", [(275, 373), (537, 373), (540, 380), (540, 512), (535, 520), (277, 520), (272, 512), (272, 380)], "TOUCHPAD", 9)],
    "dpad": {"x": 152, "y": 493, "arm": 67, "esp": 46, "rec": 0, "baixo": 93},
    "faces": {"x": 659, "y": 493, "dx": 61, "dy": 60, "r": 28, "rec": 0, "estilo": "sony"},
    "sticks": {"L": (275, 603), "R": (535, 603), "cap": 50, "base": 72},
    "pequenos": [{"nome": "SHARE", "forma": "ret", "x": 239, "y": 405, "w": 22, "h": 45},
                 {"nome": "OPTIONS", "forma": "ret", "x": 572, "y": 405, "w": 22, "h": 45},
                 {"nome": "PS", "forma": "circ", "x": 404, "y": 610, "r": 20, "texto": "PS",
                  "cor": "#c9cdd6"}],
}
_PS5_DESENHO = dict(
    _DS4_DESENHO, bbox=(0, 0, 1000, 660),
    meia=[(500, 62), (410, 58), (325, 52), (240, 58), (165, 88), (108, 148), (68, 238),
          (40, 350), (24, 460), (26, 550), (58, 610), (112, 640), (166, 612), (206, 558),
          (242, 512), (302, 496), (402, 490), (500, 492)],
    cor="#e6e8ee", realce="#f4f5f8", claro=True,
    decor=[("poli_meia", [(500, 100), (420, 102), (380, 114), (360, 170), (340, 265),
                          (296, 335), (266, 405), (280, 455), (330, 478), (420, 482),
                          (500, 483)], "#16181d", "#2a2d34"),
           ("curva_esp", [(405, 104), (372, 112), (352, 135), (342, 170)], "#4f8cff", 3)],
    decor2=[("texto", 298, 262, "CREATE", 14, "#4b515c", False),
            ("texto", 702, 262, "OPTIONS", 14, "#4b515c", False)],
    poligonos=[("TOUCHPAD", [(372, 118), (628, 118), (654, 130), (668, 280), (656, 294), (344, 294), (332, 280), (346, 130)], "TOUCHPAD", 18)]
              + _OMBROS_DS,
    dpad={"x": 185, "y": 262, "arm": 54, "esp": 40, "rec": 78},
    faces={"x": 815, "y": 262, "dx": 62, "dy": 62, "r": 34, "rec": 92, "estilo": "sony"},
    sticks={"L": (355, 410), "R": (645, 410), "cap": 52, "base": 68},
    pequenos=[{"nome": "SHARE", "forma": "ret", "x": 298, "y": 212, "w": 34, "h": 70},
              {"nome": "OPTIONS", "forma": "ret", "x": 702, "y": 212, "w": 34, "h": 70},
              {"nome": "PS", "forma": "circ", "x": 500, "y": 446, "r": 24, "texto": "PS",
               "cor": "#c9cdd6"}])

# PS5 (DualSense): imagem única com as duas vistas (assets/ps5.png). Controle branco ->
# fundo escuro para dar contraste. Na vista traseira o lado esquerdo da foto é o direito.
_PS5 = {
    "bbox": (0, 0, 731, 740), "foto": "ps5.png", "claro": True,
    "canvas_w": 720, "canvas_h": 560, "area": (60, 18, 600, 520),
    "alternativa": _PS5_DESENHO,
    "badges": {"R1": (-41, 150), "R2": (-66, 240), "L1": (772, 150), "L2": (797, 240),
               "DPAD": (149, 523), "TRIANGLE": (667, 341), "CIRCLE": (681, 440),
               "CROSS": (560, 536), "SQUARE": (519, 401),
               "LSTICK": (239, 590), "RSTICK": (499, 590),
               "SHARE": (149, 368), "OPTIONS": (500, 338), "TOUCHPAD": (359, 426),
               "PS": (357, 552)},
    "poligonos": [
        ("R1", [(77, 124), (86, 110), (104, 105), (162, 105), (178, 112), (185, 128), (185, 186), (77, 186)], "R1", 9),
        ("R2", [(78, 193), (184, 193), (183, 228), (175, 258), (164, 278), (146, 286), (124, 286), (110, 276), (96, 252), (84, 222)], "R2", 9),
        ("L1", [(655, 124), (646, 110), (628, 105), (570, 105), (554, 112), (547, 128), (547, 186), (655, 186)], "L1", 9),
        ("L2", [(654, 193), (548, 193), (549, 228), (557, 258), (568, 278), (586, 286), (608, 286), (622, 276), (636, 252), (648, 222)], "L2", 9),
        ("TOUCHPAD", [(245, 334), (477, 334), (481, 344), (469, 417), (453, 452), (433, 462), (293, 462), (273, 452), (255, 417), (243, 344)], "TOUCHPAD", 9)],
    "dpad": {"x": 167, "y": 441, "arm": 54, "esp": 37, "rec": 0, "baixo": 54},
    "faces": {"x": 560, "y": 440, "dx": 46, "dy": 46, "r": 22, "rec": 0, "estilo": "sony"},
    "sticks": {"L": (266, 525), "R": (466, 525), "cap": 36, "base": 46},
    "pequenos": [{"nome": "SHARE", "forma": "ret", "x": 217, "y": 370, "w": 17, "h": 30},
                 {"nome": "OPTIONS", "forma": "ret", "x": 511, "y": 370, "w": 17, "h": 30},
                 {"nome": "PS", "forma": "circ", "x": 357, "y": 518, "r": 16, "texto": "PS",
                  "cor": "#c9cdd6"}],
}

_LB = [(105, 120), (130, 86), (195, 66), (310, 60), (385, 70), (385, 92), (325, 92),
       (205, 108), (145, 136)]
_LT = [(130, 60), (150, 22), (210, 4), (290, 2), (350, 20), (352, 64), (260, 74)]
_XB_OMBROS = [("L2", _LT, "LT", 22), ("L1", _LB, "LB", 22),
              ("R2", _esp(_LT, 500), "RT", 22), ("R1", _esp(_LB, 500), "RB", 22)]
_X360_DESENHO = {
    "bbox": (0, 0, 1000, 680),
    "meia": [(500, 78), (420, 74), (335, 66), (250, 68), (175, 88), (115, 132), (68, 200),
             (36, 300), (20, 410), (22, 520), (44, 605), (90, 648), (142, 636), (182, 588),
             (218, 524), (262, 500), (335, 482), (420, 477), (500, 477)],
    "cor": "#2a2d34", "realce": "#32363f", "claro": False,
    "decor": [("oval", 500, 200, 46, "", "#6fd36f", 3)],
    "decor2": [],
    "poligonos": _XB_OMBROS,
    "dpad": {"x": 385, "y": 415, "arm": 50, "esp": 38, "rec": 0, "baixo": 50},
    "faces": {"x": 765, "y": 215, "dx": 58, "dy": 58, "r": 32, "rec": 0, "estilo": "xbox"},
    "sticks": {"L": (235, 215), "R": (615, 412), "cap": 46, "base": 62},
    "pequenos": [{"nome": "PS", "forma": "circ", "x": 500, "y": 200, "r": 36, "texto": "X",
                  "cor": "#6fd36f"},
                 {"nome": "SHARE", "forma": "circ", "x": 410, "y": 240, "r": 20, "texto": "◂",
                  "cor": "#c9cdd6"},
                 {"nome": "OPTIONS", "forma": "circ", "x": 590, "y": 240, "r": 20, "texto": "≡",
                  "cor": "#c9cdd6"}],
}
# Xbox 360: imagem única com as duas vistas (assets/x360.png). Na vista traseira o lado
# esquerdo da foto é o direito do controle (RB/RT impressos à esquerda).
_X360 = {
    "bbox": (0, 0, 758, 876), "foto": "x360.png", "claro": False,
    "canvas_w": 720, "canvas_h": 560, "area": (60, 18, 600, 520),
    "alternativa": _X360_DESENHO,
    "badges": {"R1": (-46, 190), "R2": (-75, 292), "L1": (804, 190), "L2": (833, 292),
               "LSTICK": (150, 428), "RSTICK": (500, 715), "DPAD": (255, 730),
               "PS": (379, 572), "SHARE": (300, 548), "OPTIONS": (458, 548),
               "TRIANGLE": (630, 455), "CIRCLE": (692, 512), "CROSS": (576, 612),
               "SQUARE": (514, 466)},
    "poligonos": [
        ("R1", [(58, 170), (66, 162), (196, 162), (203, 170), (203, 212), (196, 219), (66, 219), (58, 212)], "RB", 9),
        ("R2", [(117, 232), (179, 232), (179, 290), (177, 340), (168, 353), (131, 353), (122, 340), (118, 290)], "RT", 9),
        ("L1", [(700, 170), (692, 162), (562, 162), (555, 170), (555, 212), (562, 219), (692, 219), (700, 212)], "LB", 9),
        ("L2", [(641, 232), (579, 232), (579, 290), (581, 340), (590, 353), (627, 353), (636, 340), (640, 290)], "LT", 9)],
    "dpad": {"x": 273, "y": 631, "arm": 54, "esp": 45, "rec": 0, "baixo": 76},
    "faces": {"x": 576, "y": 512, "dx": 54, "dy": 53, "r": 24, "rec": 0, "estilo": "xbox"},
    "sticks": {"L": (176, 508), "R": (474, 628), "cap": 48, "base": 68},
    "pequenos": [{"nome": "SHARE", "forma": "ret", "x": 305, "y": 515, "w": 31, "h": 26},
                 {"nome": "OPTIONS", "forma": "ret", "x": 451, "y": 515, "w": 31, "h": 26},
                 {"nome": "PS", "forma": "circ", "x": 379, "y": 516, "r": 38, "texto": "X",
                  "cor": "#6fd36f"}],
}
_XSERIES_DESENHO = dict(
    _X360_DESENHO,
    meia=[(500, 76), (420, 72), (335, 64), (250, 66), (178, 86), (120, 128), (76, 196),
          (48, 296), (34, 404), (34, 510), (54, 595), (98, 640), (150, 630), (190, 584),
          (224, 522), (266, 500), (338, 483), (420, 478), (500, 478)],
    decor=[],
    pequenos=[{"nome": "PS", "forma": "circ", "x": 500, "y": 190, "r": 34, "texto": "X",
               "cor": "#e6e8ee"},
              {"nome": "SHARE", "forma": "circ", "x": 415, "y": 235, "r": 18, "texto": "▭",
               "cor": "#c9cdd6"},
              {"nome": "OPTIONS", "forma": "circ", "x": 585, "y": 235, "r": 18, "texto": "≡",
               "cor": "#c9cdd6"}])

# Xbox Series: imagem única com as duas vistas (assets/xseries.png). É o controle da
# geração atual (tem o botão Share de captura, que o controle virtual não tem).
# Na vista traseira o lado esquerdo da foto é o direito do controle (RB/RT impressos à esquerda).
_XSERIES = {
    "bbox": (0, 0, 752, 884), "foto": "xseries.png", "claro": False,
    "canvas_w": 720, "canvas_h": 560, "area": (60, 18, 600, 520),
    "alternativa": _XSERIES_DESENHO,
    "badges": {"R1": (-45, 165), "R2": (-75, 268), "L1": (797, 165), "L2": (827, 268),
               "LSTICK": (177, 445), "RSTICK": (475, 702), "DPAD": (250, 714),
               "PS": (482, 424), "SHARE": (300, 548), "OPTIONS": (452, 548),
               "TRIANGLE": (632, 430), "CIRCLE": (687, 507), "CROSS": (570, 606),
               "SQUARE": (505, 592)},
    "poligonos": [
        ("R1", [(72, 176), (82, 146), (109, 132), (204, 126), (242, 132), (247, 151), (247, 204), (78, 204)], "RB", 9),
        ("R2", [(72, 210), (194, 210), (194, 256), (189, 296), (180, 321), (166, 329), (114, 329), (94, 316), (82, 276), (74, 236)], "RT", 9),
        ("L1", [(681, 176), (671, 146), (644, 132), (549, 126), (511, 132), (506, 151), (506, 204), (675, 204)], "LB", 9),
        ("L2", [(681, 210), (559, 210), (559, 256), (564, 296), (573, 321), (587, 329), (639, 329), (659, 316), (671, 276), (679, 236)], "LT", 9)],
    "dpad": {"x": 276, "y": 628, "arm": 50, "esp": 37, "rec": 0, "baixo": 61},
    "faces": {"x": 570, "y": 507, "dx": 51, "dy": 50, "r": 27, "rec": 0, "estilo": "xbox"},
    "sticks": {"L": (177, 507), "R": (475, 622), "cap": 38, "base": 54},
    "pequenos": [{"nome": "SHARE", "forma": "circ", "x": 321, "y": 507, "r": 17, "texto": "▭", "cor": "#c9cdd6"},
                 {"nome": "OPTIONS", "forma": "circ", "x": 430, "y": 507, "r": 17, "texto": "≡", "cor": "#c9cdd6"},
                 {"nome": "PS", "forma": "circ", "x": 376, "y": 430, "r": 31, "texto": "X", "cor": "#e6e8ee"}],
}
SPECS = {"ps2": _PS2, "ps3": _PS3, "ds4": _DS4, "ps5": _PS5,
         "x360": _X360, "xseries": _XSERIES}


# ---------------------------------------------------------------- interface gráfica
BG, CORPO, BORDA, BASE = "#16181d", "#2a2d34", "#4a505c", "#3b3f48"
DESTAQUE, HOVER, TXT, OKC, VAZIO = "#4fc3f7", "#ffd54f", "#c9cdd6", "#9ecbff", "#7a7f8a"

BOTOES_SIMPLES = {"CROSS", "CIRCLE", "SQUARE", "TRIANGLE", "L1", "R1", "SHARE",
                  "OPTIONS", "PS", "TOUCHPAD"}
PARTE_DO_EIXO = {"l2": "L2", "r2": "R2"}
GRUPO_PARTE = {"dpad": "DPAD", "lstick": "LSTICK", "rstick": "RSTICK"}
PARTE_GRUPO = {v: k for k, v in GRUPO_PARTE.items()}
ROT_GRUPO = {"dpad": "D-pad", "lstick": "Analógico esquerdo", "rstick": "Analógico direito"}
ROT_DIR = {"cima": "CIMA", "baixo": "BAIXO", "esquerda": "a ESQUERDA", "direita": "a DIREITA"}
SETAS = {"cima": "▲", "baixo": "▼", "esquerda": "◀", "direita": "▶"}
MSG_PADRAO = ("Clique numa parte do controle para mapear. Passe o mouse sobre o D-pad ou um "
              "analógico para ver as setas das direções. Botão direito: limpar / mais opções.")
COR_SETA, COR_SETA_VAZIA, COR_SETA_VIVA = "#1e88e5", "#6b7280", "#69f0ae"
_SETA_HAT = {(0, 1): "↑", (0, -1): "↓", (-1, 0): "←", (1, 0): "→"}


def fonte_curta(f):
    """Texto compacto de uma entrada: B13 (botão), H0→ (hat), E2− (eixo)."""
    if not f:
        return "—"
    t = f.get("tipo")
    if t == "botao":
        return "B%d" % f["indice"]
    if t == "hat":
        return "H%d%s" % (f["indice"], _SETA_HAT.get((f.get("x", 0), f.get("y", 0)), ""))
    if t == "eixo":
        return "E%d%s" % (f["indice"], "+" if f.get("sinal", 1) > 0 else "−")
    return "?"


def fonte_longa(f):
    t = f.get("tipo")
    if t == "botao":
        return "botão %d" % f["indice"]
    if t == "hat":
        return "hat %d %s" % (f["indice"], _SETA_HAT.get((f.get("x", 0), f.get("y", 0)), ""))
    return "eixo %d (%s)" % (f["indice"], "sentido +" if f.get("sinal", 1) > 0 else "sentido −")


# ================================================================ imagem personalizada do controle
# O programa reconhece a foto do controle (fundo, vistas, analógicos, botões coloridos) e monta
# sozinho as áreas clicáveis; tudo pode ser ajustado depois no editor. Usa só o pygame.
PASTA_LAYOUTS = os.path.join(PASTA, "layouts")
AREA_IMG = (600, 520)                      # tamanho máximo da foto dentro do desenho
ESTILOS_LAYOUT = {"ps_classico": "PlayStation clássico (PS2 / PS3)",
                  "ps_moderno": "PlayStation moderno (PS4 / PS5)",
                  "xbox_360": "Xbox 360",
                  "xbox_moderno": "Xbox One / Series"}
ESTILO_DO_TIPO = {"ps2": "ps_classico", "ps3": "ps_classico", "ds4": "ps_moderno", "ps5": "ps_moderno",
                  "x360": "xbox_360", "xseries": "xbox_moderno"}
NOMES_FACES = ("TRIANGLE", "CIRCLE", "CROSS", "SQUARE")      # cima, direita, baixo, esquerda
# Modelos médios de cada estilo, medidos nas fotos de referência. Posições relativas ao corpo do
# controle na vista da frente (largura fw e altura fh); polígonos relativos à vista traseira.
MODELOS_LAYOUT = {'ps_classico': {'L': (0.3483, 0.6608),
                 'R': (0.6525, 0.6608),
                 'arm': 0.0806,
                 'dpad': (0.1902, 0.3982),
                 'estilo_faces': 'sony',
                 'faces': (0.7998, 0.3959),
                 'fdx': 0.0861,
                 'fdy': 0.0789,
                 'fr': 0.0383,
                 'peq': {'OPTIONS': ('ret', (0.5884, 0.3964), (0.0625, 0.0397)),
                         'PS': ('circ', (0.501, 0.4835), 0.0295),
                         'SHARE': ('ret', (0.4037, 0.3979), (0.0499, 0.0325))},
                 'poli': {'L1': [(0.7881, 0.5353), (0.8043, 0.5295), (0.9167, 0.5295), (0.9275, 0.5571),
                                 (0.9275, 0.6576), (0.9167, 0.6799), (0.7935, 0.6799), (0.7826, 0.6522)],
                          'L2': [(0.7839, 0.7634), (0.8002, 0.7522), (0.9195, 0.7522), (0.9304, 0.7857),
                                 (0.9304, 0.9531), (0.9167, 0.9866), (0.7922, 0.9866), (0.7759, 0.9531)],
                          'R1': [(0.0826, 0.5295), (0.0989, 0.5241), (0.2126, 0.5241), (0.2234, 0.5518),
                                 (0.2234, 0.6464), (0.2126, 0.6714), (0.0881, 0.6714), (0.0772, 0.6464)],
                          'R2': [(0.0907, 0.758), (0.1069, 0.7469), (0.218, 0.7469), (0.2289, 0.7804),
                                 (0.2289, 0.9473), (0.2154, 0.9781), (0.0989, 0.9781), (0.0839, 0.9473)]},
                 'rb': 0.1015},
 'ps_moderno': {'L': (0.3403, 0.5028),
                'R': (0.6597, 0.5028),
                'arm': 0.0842,
                'dpad': (0.1858, 0.2943),
                'estilo_faces': 'sony',
                'faces': (0.8108, 0.2931),
                'fdx': 0.0741,
                'fdy': 0.0735,
                'fr': 0.0348,
                'peq': {'OPTIONS': ('ret', (0.7182, 0.1229), (0.0271, 0.0516)),
                        'PS': ('circ', (0.4922, 0.5014), 0.0251),
                        'SHARE': ('ret', (0.2792, 0.1229), (0.0271, 0.0516))},
                'poli': {'L1': [(0.9097, 0.5353), (0.8996, 0.4847), (0.8774, 0.4595), (0.7885, 0.4595),
                                (0.7737, 0.4847), (0.7661, 0.5353), (0.7676, 0.6211), (0.9097, 0.6211)],
                         'L2': [(0.9097, 0.6337), (0.7676, 0.6337), (0.7649, 0.7253), (0.7749, 0.8363),
                                (0.7897, 0.9411), (0.8033, 0.9884), (0.8429, 0.9884), (0.8552, 0.9411),
                                (0.8848, 0.8363), (0.9047, 0.7253)],
                         'R1': [(0.0914, 0.5353), (0.1014, 0.4847), (0.1236, 0.4595), (0.2125, 0.4595),
                                (0.2273, 0.4847), (0.2349, 0.5353), (0.2337, 0.6211), (0.0914, 0.6211)],
                         'R2': [(0.0914, 0.6337), (0.2337, 0.6337), (0.2361, 0.7253), (0.2261, 0.8363),
                                (0.2113, 0.9411), (0.1977, 0.9884), (0.1581, 0.9884), (0.1458, 0.9411),
                                (0.1162, 0.8363), (0.0963, 0.7253)],
                         'TOUCHPAD': [(0.3398, 1.1816), (0.6637, 1.1816), (0.6674, 1.2037), (0.6674, 1.6216),
                                      (0.6612, 1.6474), (0.3423, 1.6474), (0.3361, 1.6216),
                                      (0.3361, 1.2037)]},
                'rb': 0.0809},
 'xbox_360': {'L': (0.2075, 0.2512),
              'R': (0.6369, 0.4976),
              'arm': 0.0779,
              'dpad': (0.3473, 0.5038),
              'estilo_faces': 'xbox',
              'faces': (0.7837, 0.2592),
              'fdx': 0.0779,
              'fdy': 0.0765,
              'fr': 0.0345,
              'peq': {'OPTIONS': ('ret', (0.6037, 0.2654), (0.0447, 0.0375)),
                      'PS': ('circ', (0.4999, 0.2675), 0.0547),
                      'SHARE': ('ret', (0.3933, 0.2654), (0.0447, 0.0375))},
              'poli': {'L1': [(0.9233, 0.478), (0.9129, 0.4555), (0.7413, 0.4555), (0.7322, 0.478),
                              (0.7322, 0.5971), (0.7413, 0.6172), (0.9129, 0.6172), (0.9233, 0.5971)],
                       'L2': [(0.8456, 0.6541), (0.7638, 0.6541), (0.7638, 0.8187), (0.7664, 0.9608),
                              (0.7782, 0.9976), (0.8271, 0.9976), (0.8389, 0.9608), (0.8442, 0.8187)],
                       'R1': [(0.0764, 0.478), (0.0871, 0.4555), (0.2584, 0.4555), (0.2678, 0.478),
                              (0.2678, 0.5971), (0.2584, 0.6172), (0.0871, 0.6172), (0.0764, 0.5971)],
                       'R2': [(0.1544, 0.6541), (0.2362, 0.6541), (0.2362, 0.8187), (0.2336, 0.9608),
                              (0.2216, 0.9976), (0.1729, 0.9976), (0.1609, 0.9608), (0.1556, 0.8187)]},
              'rb': 0.0981},
 'xbox_moderno': {'L': (0.2361, 0.2826),
                  'R': (0.6336, 0.5046),
                  'arm': 0.0667,
                  'dpad': (0.3683, 0.5161),
                  'estilo_faces': 'xbox',
                  'faces': (0.7603, 0.2826),
                  'fdx': 0.068,
                  'fdy': 0.0667,
                  'fr': 0.0361,
                  'peq': {'OPTIONS': ('circ', (0.5735, 0.2827), 0.0227),
                          'PS': ('circ', (0.5015, 0.1342), 0.0413),
                          'SHARE': ('circ', (0.4281, 0.2827), 0.0227)},
                  'poli': {'L1': [(0.9063, 0.5254), (0.893, 0.436), (0.857, 0.3939), (0.7305, 0.3761),
                                  (0.6801, 0.3939), (0.6733, 0.4508), (0.6733, 0.6091), (0.8984, 0.6091)],
                           'L2': [(0.9063, 0.6269), (0.7439, 0.6269), (0.7439, 0.7645), (0.7507, 0.8838),
                                  (0.7627, 0.9584), (0.7812, 0.9822), (0.8505, 0.9822), (0.8769, 0.9437),
                                  (0.893, 0.8244), (0.9036, 0.7046)],
                           'R1': [(0.0959, 0.5254), (0.109, 0.436), (0.145, 0.3939), (0.2715, 0.3761),
                                  (0.3222, 0.3939), (0.3287, 0.4508), (0.3287, 0.6091), (0.1038, 0.6091)],
                           'R2': [(0.0959, 0.6269), (0.2581, 0.6269), (0.2581, 0.7645), (0.2516, 0.8838),
                                  (0.2396, 0.9584), (0.2208, 0.9822), (0.1518, 0.9822), (0.1251, 0.9437),
                                  (0.109, 0.8244), (0.0984, 0.7046)]},
                  'rb': 0.0721}}


class _Luz:
    """Luminância e cor da imagem em listas, para análise rápida sem numpy."""
    def __init__(self, surf):
        self.W, self.H = surf.get_size()
        conv = getattr(pygame.image, "tobytes", None) or pygame.image.tostring
        self.raw = conv(surf, "RGBA")
        r, g, b = self.raw[0::4], self.raw[1::4], self.raw[2::4]
        self.lum = [0.299 * x + 0.587 * y + 0.114 * z for x, y, z in zip(r, g, b)]

    def L(self, x, y):
        x, y = int(round(x)), int(round(y))
        return self.lum[y * self.W + x] if 0 <= x < self.W and 0 <= y < self.H else 0.0

    def rgba(self, x, y):
        i = (y * self.W + x) * 4
        return self.raw[i], self.raw[i + 1], self.raw[i + 2], self.raw[i + 3]


def mascara_primeiro_plano(surf, tol=30):
    """Máscara do controle: usa a transparência da imagem ou remove um fundo liso."""
    W, H = surf.get_size()
    opaco = pygame.mask.from_surface(surf, 40)
    if opaco.count() < 0.985 * W * H:                       # já vem com fundo transparente
        return opaco
    bordas = [surf.get_at((x, 0))[:3] for x in range(0, W, 2)] + [surf.get_at((x, H - 1))[:3] for x in range(0, W, 2)] \
        + [surf.get_at((0, y))[:3] for y in range(0, H, 2)] + [surf.get_at((W - 1, y))[:3] for y in range(0, H, 2)]
    bg = tuple(sorted(c[i] for c in bordas)[len(bordas) // 2] for i in range(3))
    igual = pygame.mask.from_threshold(surf, bg, (tol, tol, tol, 255))
    borda = pygame.Mask((W, H))
    for x in range(W):
        borda.set_at((x, 0), 1)
        borda.set_at((x, H - 1), 1)
    for y in range(H):
        borda.set_at((0, y), 1)
        borda.set_at((W - 1, y), 1)
    fundo = pygame.Mask((W, H))
    for comp in igual.connected_components():
        if comp.overlap(borda, (0, 0)):
            fundo.draw(comp, (0, 0))
    fundo.invert()                                            # o que não é fundo
    limpo = pygame.Mask((W, H))
    for comp in fundo.connected_components(max(30, int(0.003 * W * H))):
        limpo.draw(comp, (0, 0))
    return limpo


def separar_vistas(mask):
    """Devolve (frente, costas) como retângulos (x, y, w, h); costas é None se houver uma vista só.
    A vista da frente é a mais alta; vistas são agrupadas por sobreposição vertical."""
    W, H = mask.get_size()
    total = max(1, mask.count())
    caixas = []
    for comp in mask.connected_components(max(30, int(0.004 * W * H))):
        rs = comp.get_bounding_rects()
        r = rs[0].unionall(rs[1:]) if len(rs) > 1 else rs[0]
        caixas.append([r.left, r.top, r.right, r.bottom, comp.count()])
    caixas.sort(key=lambda c: c[1])
    grupos = []
    for c in caixas:
        if grupos and c[1] < grupos[-1][3]:                   # sobrepõe na vertical: mesma vista
            g = grupos[-1]
            g[0], g[1], g[2], g[3], g[4] = min(g[0], c[0]), min(g[1], c[1]), max(g[2], c[2]), max(g[3], c[3]), g[4] + c[4]
        else:
            grupos.append(list(c))
    grupos = [g for g in grupos if g[4] >= 0.08 * total]
    if not grupos:
        return None
    grupos.sort(key=lambda g: -g[4])
    grupos = grupos[:2]
    vistas = [(g[0], g[1], g[2] - g[0], g[3] - g[1]) for g in grupos]
    vistas.sort(key=lambda v: -v[3])                          # a mais alta é a frente
    return vistas[0], (vistas[1] if len(vistas) > 1 else None)


def _faces_por_cor(im, c0, dx, dy, fw):
    """Acha os símbolos/letras coloridos dos 4 botões de ação perto da posição prevista."""
    jan = int(fw * 0.19)
    m = pygame.Mask((im.W, im.H))
    for y in range(max(0, int(c0[1] - jan)), min(im.H, int(c0[1] + jan))):
        for x in range(max(0, int(c0[0] - jan)), min(im.W, int(c0[0] + jan))):
            r, g, b, a = im.rgba(x, y)
            if a < 200:
                continue
            mx, mn = max(r, g, b), min(r, g, b)
            if mx > 64 and mn <= mx * 0.78:                   # saturação > ~0,22 e valor > ~0,25
                m.set_at((x, y), 1)
    manchas = [(c.centroid(), c.count()) for c in m.connected_components(12)]
    esperado = {"TRIANGLE": (c0[0], c0[1] - dy), "CIRCLE": (c0[0] + dx, c0[1]),
                "CROSS": (c0[0], c0[1] + dy), "SQUARE": (c0[0] - dx, c0[1])}
    achados = {}
    for nome, (ex, ey) in esperado.items():
        cand = sorted((math.hypot(x - ex, y - ey), x, y) for (x, y), n in manchas)
        if cand and cand[0][0] <= fw * 0.06:
            achados[nome] = (cand[0][1], cand[0][2])
    return achados


def _ajustar_faces(achados, c0, dx0, dy0):
    """Com 3 ou 4 botões achados, calcula centro e espaçamento reais (a cruz é simétrica)."""
    t, b, l, r = (achados.get(n) for n in ("TRIANGLE", "CROSS", "SQUARE", "CIRCLE"))
    dx = (r[0] - l[0]) / 2.0 if (l and r) else dx0
    dy = (b[1] - t[1]) / 2.0 if (t and b) else dy0
    xs = [p[0] for p in (t, b) if p] + ([l[0] + dx] if l else []) + ([r[0] - dx] if r else [])
    ys = [p[1] for p in (l, r) if p] + ([t[1] + dy] if t else []) + ([b[1] - dy] if b else [])
    return (sum(xs) / len(xs), sum(ys) / len(ys)), dx, dy


def _melhor_circulo(im, cx0, cy0, rmin, rmax, busca_x, busca_y, passo=3, n=28):
    """Procura o círculo de maior contraste na borda (analógico) perto da posição prevista."""
    angs = [(math.cos(2 * math.pi * i / n), math.sin(2 * math.pi * i / n)) for i in range(n)]
    melhor = (-1.0, cx0, cy0, rmin)
    for dy in range(-busca_y, busca_y + 1, passo):
        for dx in range(-busca_x, busca_x + 1, passo):
            cx, cy = cx0 + dx, cy0 + dy
            peso = 1.0 - 0.25 * math.hypot(dx / float(max(1, busca_x)), dy / float(max(1, busca_y))) / 1.42
            for r in range(int(rmin), int(rmax) + 1, 2):
                tot = 0.0
                for ca, sa in angs:
                    tot += abs(im.L(cx + ca * (r + 2), cy + sa * (r + 2)) - im.L(cx + ca * (r - 2), cy + sa * (r - 2)))
                sc = tot / n * peso
                if sc > melhor[0]:
                    melhor = (sc, cx, cy, r)
    return melhor


def detectar_layout(surf, estilo, modelos=None):
    """Reconhece a foto do controle e devolve o layout (posições em pixels da própria foto)."""
    m = (modelos or MODELOS_LAYOUT)[estilo]
    W, H = surf.get_size()
    vistas = separar_vistas(mascara_primeiro_plano(surf))
    if vistas is None:
        raise ValueError("Não encontrei o controle na imagem.")
    (fx, fy, fw, fh), costas = vistas
    im = _Luz(surf)
    P = lambda p: [fx + p[0] * fw, fy + p[1] * fh]
    aviso = []
    # ---- botões de ação: cor dos símbolos; senão, o modelo do estilo
    c0, dx, dy, r = P(m["faces"]), m["fdx"] * fw, m["fdy"] * fw, m["fr"] * fw
    achados = _faces_por_cor(im, c0, dx, dy, fw)
    por_cor = len(achados) >= 3
    if por_cor:
        c0, dx, dy = _ajustar_faces(achados, c0, dx, dy)
    faces = {"TRIANGLE": [c0[0], c0[1] - dy], "CIRCLE": [c0[0] + dx, c0[1]],
             "CROSS": [c0[0], c0[1] + dy], "SQUARE": [c0[0] - dx, c0[1]]}
    for nome, p in achados.items():
        if por_cor:
            faces[nome] = [p[0], p[1]]
    # ---- analógicos: círculo de maior contraste perto do modelo
    rb = m["rb"] * fw
    sticks = {}
    for lado in ("L", "R"):
        px, py = P(m[lado])
        sc, cx, cy, rr = _melhor_circulo(im, int(px), int(py), rb * 0.5, rb * 0.95,
                                         int(fw * 0.045), int(fh * 0.06))
        sticks[lado] = [cx, cy] if sc > 6.0 else [px, py]
    # ---- ombros: vista traseira, se houver; senão, cantos de cima da frente
    poligonos = []
    if costas:
        bx, by, bw, bh = costas
        for nome, pts in m["poli"].items():
            poligonos.append({"nome": nome, "pts": [[bx + x * bw, by + y * bh] for x, y in pts]})
    else:
        aviso.append("A imagem tem uma vista só: os ombros (L1/L2/R1/R2) foram colocados no topo; ajuste-os no editor.")
        for nome, (x0, x1, y0, y1) in {"L2": (0.05, 0.27, 0.0, 0.09), "L1": (0.05, 0.27, 0.10, 0.19),
                                       "R2": (0.73, 0.95, 0.0, 0.09), "R1": (0.73, 0.95, 0.10, 0.19)}.items():
            poligonos.append({"nome": nome, "pts": [[fx + x0 * fw, fy + y0 * fh], [fx + x1 * fw, fy + y0 * fh],
                                                    [fx + x1 * fw, fy + y1 * fh], [fx + x0 * fw, fy + y1 * fh]]})
    pequenos = []
    for nome, (forma, pos, tam) in m["peq"].items():
        x, y = P(pos)
        if forma == "ret":
            pequenos.append({"nome": nome, "forma": "ret", "x": x, "y": y, "w": tam[0] * fw, "h": tam[1] * fw})
        else:
            pequenos.append({"nome": nome, "forma": "circ", "x": x, "y": y, "r": tam * fw})
    dp = P(m["dpad"])
    return {"versao": 1, "estilo": estilo, "w": W, "h": H, "claro": False,
            "faces": {"estilo": m["estilo_faces"], "r": r, "pos": faces},
            "dpad": {"x": dp[0], "y": dp[1], "arm": m["arm"] * fw},
            "sticks": {"L": sticks["L"], "R": sticks["R"], "base": rb, "cap": rb * 0.72},
            "pequenos": pequenos, "poligonos": poligonos,
            "diagnostico": {"vistas": 2 if costas else 1, "faces_por_cor": por_cor, "avisos": aviso}}


def preparar_imagem(origem, destino_png, remover_fundo=True):
    """Lê qualquer imagem, tira o fundo liso, recorta e reduz para caber no desenho.
    Salva um PNG e devolve a superfície pronta (com transparência)."""
    surf = pygame.image.load(origem).convert_alpha()
    W, H = surf.get_size()
    esc = min(AREA_IMG[0] / float(W), AREA_IMG[1] / float(H))
    surf = pygame.transform.smoothscale(surf, (max(50, int(W * esc)), max(50, int(H * esc))))
    mask = mascara_primeiro_plano(surf)
    if remover_fundo:
        corte = pygame.Surface(surf.get_size(), pygame.SRCALPHA)
        corte.fill((0, 0, 0, 0))
        corte.blit(surf, (0, 0))
        solido = mask.to_surface(setcolor=(255, 255, 255, 255), unsetcolor=(0, 0, 0, 0))
        corte.blit(solido, (0, 0), special_flags=pygame.BLEND_RGBA_MIN)
        surf = corte
        mask = pygame.mask.from_surface(surf, 40)
    rs = mask.get_bounding_rects()
    caixa = rs[0].unionall(rs[1:]) if len(rs) > 1 else rs[0]
    caixa = caixa.inflate(8, 8).clip(surf.get_rect())
    surf = surf.subsurface(caixa).copy()
    os.makedirs(os.path.dirname(destino_png), exist_ok=True)
    pygame.image.save(surf, destino_png)
    return surf


def luminosidade_media(surf):
    """Média de luminância do controle (para escolher fundo claro ou escuro no desenho)."""
    im = _Luz(surf)
    tot = n = 0
    for i in range(0, im.W * im.H, 7):
        if im.raw[i * 4 + 3] > 200:
            tot += im.lum[i]
            n += 1
    return tot / n if n else 0.0


# ---------------------------------------------------------------- layouts salvos e conversões
def _slug(texto):
    s = "".join(ch.lower() if ch.isalnum() else "_" for ch in texto).strip("_")
    return "_".join(p for p in s.split("_") if p)[:40] or "imagem"


def novo_id_layout(nome):
    base = "custom_" + _slug(nome)
    lid, n = base, 2
    while os.path.exists(os.path.join(PASTA_LAYOUTS, lid + ".json")):
        lid, n = "%s_%d" % (base, n), n + 1
    return lid


def salvar_layout(lid, lay):
    os.makedirs(PASTA_LAYOUTS, exist_ok=True)
    with open(os.path.join(PASTA_LAYOUTS, lid + ".json"), "w", encoding="utf-8") as f:
        json.dump(lay, f, ensure_ascii=False)


def carregar_layout(lid):
    try:
        with open(os.path.join(PASTA_LAYOUTS, lid + ".json"), encoding="utf-8") as f:
            lay = json.load(f)
        for k in ("w", "h", "faces", "dpad", "sticks", "pequenos", "poligonos"):
            lay[k]
        return lay
    except (OSError, ValueError, KeyError, TypeError):
        return None


def listar_layouts():
    """[(id, nome)] das imagens importadas."""
    out = []
    try:
        for arq in sorted(os.listdir(PASTA_LAYOUTS)):
            if arq.endswith(".json"):
                lid = arq[:-5]
                lay = carregar_layout(lid)
                if lay and os.path.exists(os.path.join(PASTA, "assets", lid + ".png")):
                    out.append((lid, lay.get("nome") or lid))
    except OSError:
        pass
    return out


def layout_para_spec(lay, tipo, foto):
    """Converte o layout (pixels da foto) na especificação que o desenho já entende."""
    W, H = lay["w"], lay["h"]
    cw, ch = max(720, W + 40), max(470, H + 40)
    pos = lay["faces"]["pos"]
    fx = sum(pos[n][0] for n in NOMES_FACES) / 4.0
    fy = sum(pos[n][1] for n in NOMES_FACES) / 4.0
    dx = (pos["CIRCLE"][0] - pos["SQUARE"][0]) / 2.0
    dy = (pos["CROSS"][1] - pos["TRIANGLE"][1]) / 2.0
    sem = TIPOS[tipo].get("sem", set())
    d, st = lay["dpad"], lay["sticks"]
    return {"bbox": (0, 0, W, H), "area": ((cw - W) / 2.0, 18, W, H), "canvas_w": cw, "canvas_h": ch,
            "foto": foto, "claro": bool(lay.get("claro")),
            "poligonos": [(p["nome"], [tuple(q) for q in p["pts"]], "", 9)
                          for p in lay["poligonos"] if p["nome"] not in sem],
            "dpad": {"x": d["x"], "y": d["y"], "arm": d["arm"], "esp": d["arm"] * 0.75},
            "faces": {"x": fx, "y": fy, "dx": dx, "dy": dy, "r": lay["faces"]["r"],
                      "estilo": lay["faces"].get("estilo"), "pos": pos},
            "sticks": {"L": tuple(st["L"]), "R": tuple(st["R"]), "base": st["base"], "cap": st["cap"]},
            "pequenos": [dict(p) for p in lay["pequenos"] if p["nome"] not in sem]}


def spec_para_layout(sp, w_img, h_img):
    """Faz o caminho inverso, para poder ajustar as imagens que já vêm com o programa."""
    x0, y0, w, h = sp["bbox"]
    aw, ah = sp["area"][2], sp["area"][3]
    esc = min(aw / float(w), ah / float(h))
    P = lambda x, y: [(x - x0) * esc, (y - y0) * esc]
    f, d, st = sp["faces"], sp["dpad"], sp["sticks"]
    pos = {"TRIANGLE": P(f["x"], f["y"] - f["dy"]), "CIRCLE": P(f["x"] + f["dx"], f["y"]),
           "CROSS": P(f["x"], f["y"] + f["dy"]), "SQUARE": P(f["x"] - f["dx"], f["y"])}
    peq = []
    for p in sp.get("pequenos", []):
        x, y = P(p["x"], p["y"])
        if p["forma"] == "ret":
            peq.append({"nome": p["nome"], "forma": "ret", "x": x, "y": y, "w": p["w"] * esc, "h": p["h"] * esc})
        else:
            peq.append({"nome": p["nome"], "forma": "circ", "x": x, "y": y, "r": p["r"] * esc})
    dx, dy = P(d["x"], d["y"])
    return {"versao": 1, "estilo": None, "w": w_img, "h": h_img, "claro": bool(sp.get("claro")),
            "faces": {"estilo": f.get("estilo"), "r": f["r"] * esc, "pos": pos},
            "dpad": {"x": dx, "y": dy, "arm": d["arm"] * esc},
            "sticks": {"L": P(*st["L"]), "R": P(*st["R"]), "base": st["base"] * esc, "cap": st["cap"] * esc},
            "pequenos": peq,
            "poligonos": [{"nome": n, "pts": [P(*q) for q in pts]} for n, pts, _, _ in sp.get("poligonos", [])]}




def iniciar_gui(minimizado=False):
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    def misturar(c1, c2, t):
        t = max(0.0, min(1.0, t))
        a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
        b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
        return "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))

    # ============================================================ painel de um controle
    class EditorLayout(tk.Toplevel):
        """Editor das áreas clicáveis. Arraste para mover, roda do mouse para mudar o tamanho,
        setas para ajuste fino; nos ombros, arraste os pontos amarelos do contorno."""

        def __init__(self, pai, lay, png, tipo, rot, ao_salvar, surf=None, ao_cancelar=None,
                     titulo="Ajustar áreas clicáveis"):
            super().__init__(pai)
            self.title(titulo)
            self.transient(pai)
            self.resizable(False, False)
            self.lay, self.png, self.tipo, self.rot = copiar(lay), png, tipo, rot
            self.ao_salvar, self.ao_cancelar, self.surf = ao_salvar, ao_cancelar, surf
            self.W, self.H = self.lay["w"], self.lay["h"]
            self.cw, self.ch = max(720, self.W + 40), max(470, self.H + 40)
            self.ox, self.oy = (self.cw - self.W) / 2.0, 18.0
            self.sel, self.arrasto = None, None
            self.var_nomes = tk.BooleanVar(value=True)
            barra = ttk.Frame(self)
            barra.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 2))
            ttk.Label(barra, text="Estilo do layout:").pack(side="left")
            self.cb_estilo = ttk.Combobox(barra, state="readonly", width=30, values=list(ESTILOS_LAYOUT.values()))
            self.cb_estilo.set(ESTILOS_LAYOUT.get(self.lay.get("estilo"), ESTILOS_LAYOUT[
                ESTILO_DO_TIPO.get(tipo, "ps_moderno")]))
            self.cb_estilo.pack(side="left", padx=6)
            if surf is not None:
                ttk.Button(barra, text="Refazer o reconhecimento", command=self.refazer).pack(side="left", padx=4)
            ttk.Checkbutton(barra, text="Mostrar nomes", variable=self.var_nomes,
                            command=self.desenhar).pack(side="left", padx=8)
            self.cv = tk.Canvas(self, width=self.cw, height=self.ch, highlightthickness=0,
                                bg="#2a2d34" if self.lay.get("claro") else "#d9dce3")
            self.cv.grid(row=1, column=0, padx=8)
            self._img = tk.PhotoImage(file=png)
            self.cv.create_image(self.ox, self.oy, anchor="nw", image=self._img)
            self.var_info = tk.StringVar()
            tk.Label(self, textvariable=self.var_info, justify="left", anchor="nw", height=3, width=1,
                     fg="#0b5394", font=("Segoe UI", 9), wraplength=self.cw - 20).grid(
                row=2, column=0, sticky="ew", padx=10, pady=(4, 0))
            fim = ttk.Frame(self)
            fim.grid(row=3, column=0, sticky="e", padx=8, pady=8)
            ttk.Button(fim, text="Cancelar", width=12, command=self.cancelar).pack(side="left", padx=4)
            ttk.Button(fim, text="Salvar e usar", width=14, command=self.salvar).pack(side="left", padx=4)
            self.cv.bind("<Button-1>", self._press)
            self.cv.bind("<B1-Motion>", self._mover_mouse)
            self.cv.bind("<ButtonRelease-1>", lambda e: setattr(self, "arrasto", None))
            self.cv.bind("<MouseWheel>", self._roda)
            self.cv.bind("<Button-4>", self._roda)
            self.cv.bind("<Button-5>", self._roda)
            for tecla, (dx, dy) in {"Left": (-1, 0), "Right": (1, 0), "Up": (0, -1), "Down": (0, 1)}.items():
                self.bind("<%s>" % tecla, lambda e, d=(dx, dy): self._nudge(*d, 1))
                self.bind("<Shift-%s>" % tecla, lambda e, d=(dx, dy): self._nudge(*d, 5))
            self.protocol("WM_DELETE_WINDOW", self.cancelar)
            self._info()
            self.desenhar()

        # ---- peças editáveis (coordenadas em pixels da foto)
        def _alvos(self):
            L = self.lay
            return ([("face", n) for n in NOMES_FACES] + [("dpad", None), ("stick", "L"), ("stick", "R")]
                    + [("peq", i) for i in range(len(L["pequenos"]))]
                    + [("poli", i) for i in range(len(L["poligonos"]))])

        def _nome(self, alvo):
            t, k = alvo
            L = self.lay
            if t == "face":
                return self.rot(k).split(" (")[0]
            if t == "dpad":
                return "D-pad"
            if t == "stick":
                return "Analóg. esq." if k == "L" else "Analóg. dir."
            if t == "peq":
                return self.rot(L["pequenos"][k]["nome"]).split(" (")[0]
            return self.rot(L["poligonos"][k]["nome"]).split(" (")[0]

        def _logico(self, alvo):
            t, k = alvo
            L = self.lay
            return (k if t == "face" else L["pequenos"][k]["nome"] if t == "peq"
                    else L["poligonos"][k]["nome"] if t == "poli" else None)

        def _geo(self, alvo):
            t, k = alvo
            L = self.lay
            if t == "face":
                x, y = L["faces"]["pos"][k]
                return ("circ", x, y, L["faces"]["r"])
            if t == "dpad":
                d = L["dpad"]
                return ("rect", d["x"] - d["arm"], d["y"] - d["arm"], d["x"] + d["arm"], d["y"] + d["arm"])
            if t == "stick":
                x, y = L["sticks"][k]
                return ("circ", x, y, L["sticks"]["base"])
            if t == "peq":
                p = L["pequenos"][k]
                if p["forma"] == "ret":
                    return ("rect", p["x"] - p["w"] / 2, p["y"] - p["h"] / 2, p["x"] + p["w"] / 2, p["y"] + p["h"] / 2)
                return ("circ", p["x"], p["y"], p["r"])
            return ("poly", L["poligonos"][k]["pts"])

        def _hit(self, x, y):
            alvos = self._alvos()
            ordem = [a for a in alvos if a[0] in ("face", "peq")] + [a for a in alvos if a[0] == "stick"] \
                + [a for a in alvos if a[0] == "dpad"]
            polis = sorted((a for a in alvos if a[0] == "poli"), key=lambda a: self._area(self._geo(a)[1]))
            for a in ordem + polis:
                g = self._geo(a)
                if g[0] == "circ" and (x - g[1]) ** 2 + (y - g[2]) ** 2 <= (g[3] + 3) ** 2:
                    return a
                if g[0] == "rect" and g[1] - 3 <= x <= g[3] + 3 and g[2] - 3 <= y <= g[4] + 3:
                    return a
                if g[0] == "poly" and _ponto_em_poligono(x, y, g[1]):
                    return a
            return None

        @staticmethod
        def _area(pts):
            return abs(sum(pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1]
                           for i in range(len(pts)))) / 2.0

        def _mover(self, alvo, dx, dy):
            t, k = alvo
            L = self.lay
            if t == "face":
                L["faces"]["pos"][k][0] += dx
                L["faces"]["pos"][k][1] += dy
            elif t == "dpad":
                L["dpad"]["x"] += dx
                L["dpad"]["y"] += dy
            elif t == "stick":
                L["sticks"][k][0] += dx
                L["sticks"][k][1] += dy
            elif t == "peq":
                L["pequenos"][k]["x"] += dx
                L["pequenos"][k]["y"] += dy
            else:
                for q in L["poligonos"][k]["pts"]:
                    q[0] += dx
                    q[1] += dy

        def _tamanho(self, alvo, f):
            t, k = alvo
            L = self.lay
            if t == "face":
                L["faces"]["r"] = max(4.0, L["faces"]["r"] * f)
            elif t == "dpad":
                L["dpad"]["arm"] = max(8.0, L["dpad"]["arm"] * f)
            elif t == "stick":
                L["sticks"]["base"] = max(8.0, L["sticks"]["base"] * f)
                L["sticks"]["cap"] = L["sticks"]["base"] * 0.72
            elif t == "peq":
                p = L["pequenos"][k]
                for c in ("r", "w", "h"):
                    if c in p:
                        p[c] = max(3.0, p[c] * f)
            else:
                pts = L["poligonos"][k]["pts"]
                cx = sum(q[0] for q in pts) / len(pts)
                cy = sum(q[1] for q in pts) / len(pts)
                for q in pts:
                    q[0], q[1] = cx + (q[0] - cx) * f, cy + (q[1] - cy) * f

        # ---- desenho
        def desenhar(self):
            cv = self.cv
            cv.delete("ov")
            sem = TIPOS[self.tipo].get("sem", set())
            for alvo in self._alvos():
                g = self._geo(alvo)
                logico = self._logico(alvo)
                cor = "#ffd54f" if alvo == self.sel else ("#9aa0a6" if logico in sem else "#1e88e5")
                larg = 3 if alvo == self.sel else 2
                dash = (4, 3) if logico in sem else ()
                ox, oy = self.ox, self.oy
                if g[0] == "circ":
                    cv.create_oval(g[1] - g[3] + ox, g[2] - g[3] + oy, g[1] + g[3] + ox, g[2] + g[3] + oy,
                                   outline=cor, width=larg, dash=dash, tags="ov")
                    tx, ty = g[1] + ox, g[2] - g[3] + oy - 8
                elif g[0] == "rect":
                    cv.create_rectangle(g[1] + ox, g[2] + oy, g[3] + ox, g[4] + oy, outline=cor, width=larg,
                                        dash=dash, tags="ov")
                    tx, ty = (g[1] + g[3]) / 2 + ox, g[2] + oy - 8
                else:
                    cv.create_polygon([c + (ox if i % 2 == 0 else oy) for q in g[1] for i, c in enumerate(q)],
                                      outline=cor, fill="", width=larg, dash=dash, tags="ov")
                    tx = sum(q[0] for q in g[1]) / len(g[1]) + ox
                    ty = sum(q[1] for q in g[1]) / len(g[1]) + oy
                if self.var_nomes.get():
                    i = cv.create_text(tx, ty, text=self._nome(alvo), fill="white", font=("Segoe UI", 8), tags="ov")
                    bb = cv.bbox(i)
                    if bb:
                        r = cv.create_rectangle(bb[0] - 3, bb[1] - 1, bb[2] + 3, bb[3] + 1, fill="#101216",
                                                outline="", tags="ov")
                        cv.tag_lower(r, i)
            if self.sel and self.sel[0] == "poli":
                for q in self.lay["poligonos"][self.sel[1]]["pts"]:
                    cv.create_oval(q[0] + self.ox - 5, q[1] + self.oy - 5, q[0] + self.ox + 5, q[1] + self.oy + 5,
                                   fill="#ffd54f", outline="#333333", tags="ov")

        def _info(self):
            d = self.lay.get("diagnostico") or {}
            linhas = ["Arraste uma peça para mover · roda do mouse: tamanho · setas: ajuste fino (Shift: mais) · "
                      "nos ombros, arraste os pontos amarelos do contorno."]
            if d:
                linhas.append("Reconhecimento: %d vista(s); botões de ação %s." % (
                    d.get("vistas", 1), "achados pela cor dos símbolos" if d.get("faces_por_cor")
                    else "posicionados pelo modelo do estilo (sem cor para guiar)"))
                linhas += d.get("avisos", [])
            self.var_info.set("\n".join(linhas))

        # ---- mouse e teclado
        def _press(self, e):
            x, y = e.x - self.ox, e.y - self.oy
            self.focus_set()
            if self.sel and self.sel[0] == "poli":
                for i, q in enumerate(self.lay["poligonos"][self.sel[1]]["pts"]):
                    if math.hypot(x - q[0], y - q[1]) <= 8:
                        self.arrasto = ("vertice", i, x, y)
                        return
            self.sel = self._hit(x, y)
            self.arrasto = ("mover", None, x, y) if self.sel else None
            self.desenhar()

        def _mover_mouse(self, e):
            if not self.arrasto:
                return
            modo, i, x0, y0 = self.arrasto
            x, y = e.x - self.ox, e.y - self.oy
            if modo == "vertice":
                q = self.lay["poligonos"][self.sel[1]]["pts"][i]
                q[0], q[1] = x, y
            elif self.sel:
                self._mover(self.sel, x - x0, y - y0)
            self.arrasto = (modo, i, x, y)
            self.desenhar()

        def _roda(self, e):
            alvo = self.sel or self._hit(e.x - self.ox, e.y - self.oy)
            if not alvo:
                return
            sobe = (getattr(e, "delta", 0) > 0) or getattr(e, "num", 0) == 4
            self._tamanho(alvo, 1.06 if sobe else 1 / 1.06)
            self.desenhar()

        def _nudge(self, dx, dy, passo):
            if self.sel:
                self._mover(self.sel, dx * passo, dy * passo)
                self.desenhar()

        def refazer(self):
            chave = next((k for k, v in ESTILOS_LAYOUT.items() if v == self.cb_estilo.get()), "ps_moderno")
            try:
                novo = detectar_layout(self.surf, chave)
            except Exception as ex:
                messagebox.showerror("Reconhecimento", str(ex), parent=self)
                return
            novo["claro"], novo["nome"] = self.lay.get("claro"), self.lay.get("nome")
            self.lay, self.sel = novo, None
            self._info()
            self.desenhar()

        def salvar(self):
            self.ao_salvar(self.lay)
            self.destroy()

        def cancelar(self):
            if self.ao_cancelar:
                self.ao_cancelar()
            self.destroy()

    class Painel(ttk.Frame):
        def __init__(self, app, pai, sc, slot):
            super().__init__(pai)
            self.app, self.sc, self.slot = app, sc, slot
            self.emulando = False
            self.timer_captura = None
            self.sequencia = []
            self.excluir = set()
            self.parte_ativa = None
            self.partes, self.sticks, self.dpad_rects = {}, {}, {}
            self.setas, self._estado_seta, self.dir_ativa = {}, {}, None
            self.seta_hover, self._ultimo_dirs, self._msg_hover = None, None, None
            self.grupo_hover, self.geo = None, {}
            self.centro_ativo, self._ultimo_ativos = None, set()
            self._primeiro_passo = True
            self._vars_menu = []
            self.dispositivos = []
            self.cor_leg = VAZIO
            self.fundo_escuro = False
            self.cw, self.ch = 720, 470
            self.modo_imagem = False
            self.hotspots = []
            self.hover_nome = None
            self.pressionados = set()
            self._badges_ov = {}
            self._img = None
            self._montar()
            self.redesenhar()
            self.atualizar_emu()

        @property
        def uid(self):
            return self.slot.uid

        def rot(self, nome):
            return TIPOS[self.sc["tipo"]]["rotulos"].get(nome, nome)

        # ------------------------------------------------ layout
        def _montar(self):
            pad = {"padx": 8, "pady": 3}
            topo = ttk.Frame(self)
            topo.grid(row=0, column=0, columnspan=2, sticky="ew", **pad)
            ttk.Label(topo, text="Controle físico:").grid(row=0, column=0, sticky="w")
            self.cb_disp = ttk.Combobox(topo, width=42, state="readonly")
            self.cb_disp.grid(row=0, column=1, sticky="w", padx=6)
            self.cb_disp.bind("<<ComboboxSelected>>", self._mudou_disp)
            ttk.Label(topo, text="Emular como:").grid(row=1, column=0, sticky="w", pady=(4, 0))
            fr_tipo = ttk.Frame(topo)
            fr_tipo.grid(row=1, column=1, sticky="w", padx=6, pady=(4, 0))
            self.cb_tipo = ttk.Combobox(fr_tipo, width=24, state="readonly",
                                        values=[TIPOS[k]["nome"] for k in TIPOS])
            self.cb_tipo.set(TIPOS[self.sc["tipo"]]["nome"])
            self.cb_tipo.pack(side="left")
            self.btn_img = ttk.Button(fr_tipo, text="Imagem…", width=10, command=self.menu_imagem)
            self.btn_img.pack(side="left", padx=(8, 0))
            self.cb_tipo.bind("<<ComboboxSelected>>", self._mudou_tipo)
            self.var_ctrl = tk.StringVar(value="Procurando controle... (conecte o USB)")
            ttk.Label(topo, textvariable=self.var_ctrl, foreground="#5f6368"
                      ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
            self.var_emu = tk.StringVar()
            self.lbl_emu = tk.Label(topo, textvariable=self.var_emu, font=("Segoe UI", 10, "bold"))
            self.lbl_emu.grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
            self.btn_emu = ttk.Button(topo, command=self.alternar, width=36)
            self.btn_emu.grid(row=4, column=0, columnspan=2, sticky="w", pady=3)
            self.var_msg = tk.StringVar(
                value=MSG_PADRAO)
            topo.columnconfigure(1, weight=1)
            self.lbl_msg = tk.Label(topo, textvariable=self.var_msg, wraplength=700, justify="left",
                                    anchor="nw", height=2, width=1, fg="#0b5394", font=("Segoe UI", 10))
            self.lbl_msg.grid(row=5, column=0, columnspan=2, sticky="ew")
            self.lbl_msg.bind("<Configure>", lambda e: self.lbl_msg.config(wraplength=max(200, e.width - 8))
                              if int(self.lbl_msg.cget("wraplength")) != max(200, e.width - 8) else None)

            self.cv = tk.Canvas(self, width=720, height=470, bg=BG, highlightthickness=0)
            self.cv.grid(row=1, column=0, sticky="n", **pad)
            self.cv.bind("<Button-1>", lambda e: self._cv_clique(e, False))
            self.cv.bind("<Button-3>", lambda e: self._cv_clique(e, True))
            self.cv.bind("<Motion>", self._cv_mover)
            self.cv.bind("<Leave>", lambda e: self._cv_mover(None))

            baixo = ttk.Frame(self)
            baixo.grid(row=2, column=0, columnspan=2, sticky="ew", **pad)
            fa = ttk.LabelFrame(baixo, text=" Ajustes deste controle ")
            fa.grid(row=0, column=0, sticky="nw")
            ttk.Label(fa, text="Zona morta dos analógicos:").grid(row=0, column=0, sticky="w", padx=4)
            self.var_zm = tk.StringVar(value="%.2f" % self.sc["zona_morta"])
            esc = ttk.Scale(fa, from_=0.0, to=0.4, length=130, command=self._mudou_zm)
            esc.set(self.sc["zona_morta"])
            esc.grid(row=0, column=1, padx=6)
            esc.bind("<ButtonRelease-1>", lambda e: salvar_config(self.app.cfg))
            ttk.Label(fa, textvariable=self.var_zm, width=5).grid(row=0, column=2)
            ttk.Label(fa, text="Faixa dos gatilhos (L2/R2):").grid(row=1, column=0, sticky="w", padx=4)
            self.var_faixa = tk.StringVar(value=self.sc["faixa_gatilhos"])
            cb = ttk.Combobox(fa, textvariable=self.var_faixa, values=["-1a1", "0a1"],
                              width=6, state="readonly")
            cb.grid(row=1, column=1, sticky="w", padx=6)
            cb.bind("<<ComboboxSelected>>", self._mudou_faixa)
            ttk.Button(fa, text="Restaurar mapeamento padrão", command=self.restaurar
                       ).grid(row=2, column=0, columnspan=2, sticky="w", padx=4, pady=(4, 4))

            fv = ttk.LabelFrame(baixo, text=" Teste ao vivo (índices do controle físico) ")
            fv.grid(row=0, column=1, sticky="nw", padx=(10, 0))
            self.var_vivo = tk.StringVar(value="Botões: -\nEixos: -\nHat: -")
            ttk.Label(fv, textvariable=self.var_vivo, font=("Consolas", 10), width=48,
                      anchor="w", justify="left").grid(row=0, column=0, padx=6, pady=4)

        # ---- setas desenhadas em cima do D-pad e dos analógicos (estilo X360ce)
        def _geom_grupo(self, nome):
            """Centro e raio (cx, cy, R) do D-pad / analógico no desenho atual."""
            xs, ys = [], []
            for i in self.partes[nome]["shapes"][:1] if nome in self.sticks else self.partes[nome]["shapes"]:
                c = self.cv.coords(i)
                xs += c[0::2]
                ys += c[1::2]
            if not xs:
                return None
            return ((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0,
                    max(max(xs) - min(xs), max(ys) - min(ys)) / 2.0)

        def _criar_setas(self):
            self.setas, self._estado_seta, self.geo = {}, {}, {}
            vet = {"cima": (0, -1), "baixo": (0, 1), "esquerda": (-1, 0), "direita": (1, 0)}
            for nome, g in PARTE_GRUPO.items():
                if nome not in self.partes:
                    continue
                geo = self._geom_grupo(nome)
                if geo is None:
                    continue
                cx, cy, R = geo
                self.geo[g] = (cx, cy, R, nome == "DPAD")
                d, r = R * 0.60, max(8.0, R * 0.27)
                for k, (ux, uy) in vet.items():
                    ax, ay = cx + ux * d, cy + uy * d
                    t, px, py = r * 0.55, -uy, ux
                    tri = self.cv.create_polygon(
                        ax + ux * t, ay + uy * t,
                        ax - ux * t * 0.6 + px * t, ay - uy * t * 0.6 + py * t,
                        ax - ux * t * 0.6 - px * t, ay - uy * t * 0.6 - py * t,
                        fill="white", outline="", state="hidden", tags=("seta",))
                    ov = self.cv.create_oval(ax - r, ay - r, ax + r, ay + r, fill=COR_SETA_VAZIA,
                                             outline="white", width=2, state="hidden", tags=("seta",))
                    self.cv.tag_raise(tri, ov)
                    self.setas[(g, k)] = {"oval": ov, "tri": tri, "c": (ax, ay), "r": r}
                if g != "dpad":     # botão central: configura o clique do analógico (L3 / R3)
                    rc = max(7.0, R * 0.25)
                    ov = self.cv.create_oval(cx - rc, cy - rc, cx + rc, cy + rc, fill=COR_SETA_VAZIA,
                                             outline="white", width=2, state="hidden", tags=("seta",))
                    tx = self.cv.create_text(cx, cy, text="L3" if g == "lstick" else "R3",
                                             fill="white", font=("Segoe UI", 7, "bold"),
                                             state="hidden", tags=("seta",))
                    self.setas[(g, "centro")] = {"oval": ov, "tri": tx, "c": (cx, cy), "r": rc}
            self.cv.tag_raise("seta")

        def _menu_clique(self, g, ev):
            b3 = "L3" if g == "lstick" else "R3"
            i = self._idx_botao(b3)
            menu = tk.Menu(self, tearoff=0)
            menu.add_command(label="Clique do analógico %s: %s" % (b3, "botão %s" % i if i else "não mapeado"),
                             state="disabled")
            menu.add_separator()
            menu.add_command(label="Mapear clique %s (aperte o analógico no controle)" % b3,
                             command=lambda: self.mapear_clique(b3))
            menu.add_command(label="Limpar clique %s" % b3,
                             command=lambda: self.limpar("botao", b3))
            self.popup(menu, ev)

        def _grupos_visiveis(self):
            v = set()
            if self.grupo_hover:
                v.add(self.grupo_hover)
            if self.dir_ativa:
                v.add(self.dir_ativa[0])
            if self.centro_ativo:
                v.add(self.centro_ativo)
            return v

        def _grupo_em(self, x, y):
            """Grupo (dpad / lstick / rstick) cuja região está sob o mouse."""
            for g, (cx, cy, R, quadrado) in self.geo.items():
                dx, dy = abs(x - cx), abs(y - cy)
                if (max(dx, dy) if quadrado else (dx * dx + dy * dy) ** 0.5) <= R * 1.05:
                    return g
            return None

        def _seta_em(self, x, y):
            vis = self._grupos_visiveis()
            for chave, d in self.setas.items():
                if chave[0] not in vis:
                    continue
                if (x - d["c"][0]) ** 2 + (y - d["c"][1]) ** 2 <= (d["r"] + 2) ** 2:
                    return chave
            return None

        def atualizar_botoes_dir(self, dirs=None):
            """Cor de cada seta: cinza = sem mapeamento, azul = mapeada, verde = acionada
            agora no controle físico, amarela = esperando você acionar a direção."""
            vis = self._grupos_visiveis()
            for chave, d in self.setas.items():
                g, k = chave
                if k == "centro":
                    b3 = "L3" if g == "lstick" else "R3"
                    if self.centro_ativo == g:
                        fill, tri = HOVER, "#333333"
                    elif b3 in self._ultimo_ativos:
                        fill, tri = COR_SETA_VIVA, "white"
                    elif self._idx_botao(b3):
                        fill, tri = COR_SETA, "white"
                    else:
                        fill, tri = COR_SETA_VAZIA, "#d0d4da"
                    ol, w = (HOVER, 3) if (self.seta_hover == chave or self.centro_ativo == g) else ("white", 2)
                    mostrar = "normal" if g in vis else "hidden"
                    est = (fill, tri, ol, w, mostrar)
                    if self._estado_seta.get(chave) != est:
                        self.cv.itemconfig(d["oval"], fill=fill, outline=ol, width=w, state=mostrar)
                        self.cv.itemconfig(d["tri"], fill=tri, state=mostrar)
                        self._estado_seta[chave] = est
                    continue
                f = self.sc["direcoes"].get(g, {}).get(k)
                v = dirs[g][k] if dirs else 0.0
                if self.dir_ativa == chave:
                    fill, tri = HOVER, "#333333"
                elif v > 0.05:
                    fill, tri = misturar(COR_SETA, COR_SETA_VIVA, min(1.0, v * 1.3)), "white"
                elif f:
                    fill, tri = COR_SETA, "white"
                else:
                    fill, tri = COR_SETA_VAZIA, "#d0d4da"
                ol, w = (HOVER, 3) if (self.seta_hover == chave or self.dir_ativa == chave) else ("white", 2)
                mostrar = "normal" if g in vis else "hidden"
                est = (fill, tri, ol, w, mostrar)
                if self._estado_seta.get(chave) != est:
                    self.cv.itemconfig(d["oval"], fill=fill, outline=ol, width=w, state=mostrar)
                    self.cv.itemconfig(d["tri"], fill=tri, state=mostrar)
                    self._estado_seta[chave] = est

        def _dica_seta(self, chave):
            if chave and chave[1] == "centro":
                g = chave[0]
                b3 = "L3" if g == "lstick" else "R3"
                i = self._idx_botao(b3)
                if self.timer_captura is None:
                    self._msg_hover = "%s, clique do analógico (%s): %s  (clique para configurar)" % (
                        ROT_GRUPO[g], b3, "botão %s" % i if i else "não mapeado")
                    self.var_msg.set(self._msg_hover)
            elif chave:
                g, k = chave
                f = self.sc["direcoes"][g].get(k)
                if self.timer_captura is None:
                    self._msg_hover = "%s, %s: %s  (clique para mapear · botão direito limpa)" % (
                        ROT_GRUPO[g], k, fonte_longa(f) if f else "não mapeado")
                    self.var_msg.set(self._msg_hover)
            elif self._msg_hover is not None:
                if self.var_msg.get() == self._msg_hover:
                    self.var_msg.set(MSG_PADRAO)
                self._msg_hover = None

        def _set_dir_ativa(self, chave, centro=None):
            self.dir_ativa = tuple(chave.split(".")) if chave else None
            self.centro_ativo = centro
            self.atualizar_botoes_dir()

        # ---- mapear direção por direção
        def _instrucao_dir(self, g, k):
            if g == "dpad":
                return "D-pad: aperte %s no controle físico" % ROT_DIR[k]
            lado = "esquerdo" if g == "lstick" else "direito"
            return "Analógico %s: empurre para %s" % (lado, ROT_DIR[k])

        def mapear_direcao(self, g, k):
            self.iniciar_sequencia([("direcao", "%s.%s" % (g, k), self._instrucao_dir(g, k))])

        def mapear_todas(self, g):
            self.iniciar_sequencia([("direcao", "%s.%s" % (g, k), self._instrucao_dir(g, k))
                                    for k in DIRECOES])

        def mapear_combo(self, nome):
            rot = self.rot(nome)
            self.iniciar_sequencia([("combo", nome,
                "Segure ao mesmo tempo 2 entradas do controle físico (botões, D-pad ou gatilho) "
                "que acionarão: %s" % rot)])

        def mapear_clique(self, b3):
            lado = "ESQUERDO" if b3 == "L3" else "DIREITO"
            self.iniciar_sequencia([("botao", b3, "Aperte (clique) o analógico %s" % lado)])

        def limpar_direcao(self, g, k):
            self.sc["direcoes"][g][k] = None
            salvar_config(self.app.cfg)
            self.atualizar_rotulos()

        def limpar_grupo(self, g):
            for k in DIRECOES:
                self.sc["direcoes"][g][k] = None
            salvar_config(self.app.cfg)
            self.atualizar_rotulos()

        # ------------------------------------------------ desenho
        def redesenhar(self):
            self.cancelar_timer()
            self.sequencia = []
            self.parte_ativa = None
            self.partes, self.sticks, self.dpad_rects = {}, {}, {}
            self.dir_ativa, self.seta_hover, self.setas = None, None, {}
            self.grupo_hover, self.geo, self.centro_ativo = None, {}, None
            self.hotspots, self.hover_nome, self.pressionados = [], None, set()
            self.modo_imagem = False
            self.cv.delete("all")
            self.cor_leg = VAZIO
            self._desenhar_spec(self._spec_atual())
            self._criar_setas()
            self.atualizar_rotulos()
            self.cv.tag_raise("badge")
            self.cv.tag_raise("seta")

        def _img_id(self):
            """Imagem importada do modelo que este controle está emulando agora (ou None)."""
            return self.sc.get("imagens", {}).get(self.sc["tipo"])

        def _set_img(self, lid):
            self.sc.setdefault("imagens", {})
            if lid:
                self.sc["imagens"][self.sc["tipo"]] = lid
            else:
                self.sc["imagens"].pop(self.sc["tipo"], None)

        def _spec_atual(self):
            lid = self._img_id()
            if lid:
                lay = carregar_layout(lid)
                if lay and os.path.exists(os.path.join(PASTA, "assets", lid + ".png")):
                    try:
                        return layout_para_spec(lay, self.sc["tipo"], lid + ".png")
                    except (KeyError, TypeError):
                        pass
            return SPECS[TIPOS[self.sc["tipo"]]["desenho"]]

        # ---- imagem do controle: importar, reconhecer, ajustar
        def menu_imagem(self):
            m = tk.Menu(self, tearoff=0)
            m.add_command(label="Importar imagem do controle…", command=self.importar_imagem)
            m.add_command(label="Ajustar as áreas clicáveis desta imagem…", command=self.ajustar_imagem)
            lays = listar_layouts()
            if lays:
                sub = tk.Menu(m, tearoff=0)
                for lid, nome in lays:
                    sub.add_command(label=("✓ " if lid == self._img_id() else "    ") + nome,
                                    command=lambda lid=lid: self.usar_imagem(lid))
                m.add_cascade(label="Usar uma imagem importada", menu=sub)
            m.add_separator()
            m.add_command(label="Voltar à imagem original", command=lambda: self.usar_imagem(None),
                          state="normal" if self._img_id() else "disabled")
            m.add_command(label="Excluir esta imagem importada", command=self.excluir_imagem,
                          state="normal" if self._img_id() else "disabled")
            self._menu_img = m
            m.tk_popup(self.btn_img.winfo_rootx(), self.btn_img.winfo_rooty() + self.btn_img.winfo_height())

        def usar_imagem(self, lid):
            self._set_img(lid)
            salvar_config(self.app.cfg)
            self.redesenhar()
            self.var_msg.set(("Imagem trocada para %s." if lid else "Voltou à imagem original de %s.")
                             % TIPOS[self.sc["tipo"]]["curto"])

        def importar_imagem(self):
            caminho = filedialog.askopenfilename(
                parent=self, title="Escolha a foto do controle",
                filetypes=[("Imagens", "*.png *.jpg *.jpeg *.bmp *.gif *.webp"), ("Todos", "*.*")])
            if not caminho:
                return
            nome = os.path.splitext(os.path.basename(caminho))[0]
            lid = novo_id_layout(nome)
            png = os.path.join(PASTA, "assets", lid + ".png")
            try:
                self.var_msg.set("Reconhecendo a imagem…")
                self.update_idletasks()
                surf = preparar_imagem(caminho, png)
                lay = detectar_layout(surf, ESTILO_DO_TIPO.get(self.sc["tipo"], "ps_moderno"))
            except Exception as e:
                if os.path.exists(png):
                    os.remove(png)
                messagebox.showerror(
                    "Imagem do controle",
                    "Não consegui reconhecer o controle nesta imagem.\n\nUse uma foto de cima, com o controle "
                    "inteiro e fundo liso (ou PNG com fundo transparente).\n\n(%s)" % e, parent=self)
                self.var_msg.set(MSG_PADRAO)
                return
            lay["claro"] = luminosidade_media(surf) > 140
            lay["nome"] = nome

            def salvar(l):
                salvar_layout(lid, l)
                self._set_img(lid)
                salvar_config(self.app.cfg)
                self.redesenhar()
                self.var_msg.set("Imagem aplicada. Para ajustar de novo: Imagem… > Ajustar as áreas clicáveis.")

            def cancelar():
                if os.path.exists(png):
                    os.remove(png)
                self.var_msg.set(MSG_PADRAO)
            self._editor = EditorLayout(self, lay, png, self.sc["tipo"], self.rot, salvar, surf=surf,
                                        ao_cancelar=cancelar, titulo="Importar imagem — confira as áreas clicáveis")

        def ajustar_imagem(self):
            lid = self._img_id()
            lay = carregar_layout(lid) if lid else None
            png = os.path.join(PASTA, "assets", lid + ".png") if lid else None
            if lay and os.path.exists(png):
                def salvar(l):
                    salvar_layout(lid, l)
                    self.redesenhar()
                    self.var_msg.set("Áreas clicáveis atualizadas.")
                self._editor = EditorLayout(self, lay, png, self.sc["tipo"], self.rot, salvar)
                return
            sp = SPECS[TIPOS[self.sc["tipo"]]["desenho"]]
            if not sp.get("foto") or not os.path.exists(caminho_asset(sp["foto"])):
                messagebox.showinfo("Imagem do controle", "Este modelo ainda não usa uma foto. Importe uma "
                                    "imagem primeiro (Imagem… > Importar imagem do controle).", parent=self)
                return
            novo = novo_id_layout("minha " + TIPOS[self.sc["tipo"]]["curto"])
            destino = os.path.join(PASTA, "assets", novo + ".png")
            os.makedirs(os.path.dirname(destino), exist_ok=True)
            shutil.copyfile(caminho_asset(sp["foto"]), destino)
            surf = pygame.image.load(destino)
            lay = spec_para_layout(sp, surf.get_width(), surf.get_height())
            lay["nome"] = "Minha %s" % TIPOS[self.sc["tipo"]]["curto"]

            def salvar_copia(l):
                salvar_layout(novo, l)
                self._set_img(novo)
                salvar_config(self.app.cfg)
                self.redesenhar()
                self.var_msg.set("Cópia ajustada criada e em uso. A imagem original continua disponível.")

            def cancelar():
                if os.path.exists(destino):
                    os.remove(destino)
            self._editor = EditorLayout(self, lay, destino, self.sc["tipo"], self.rot, salvar_copia,
                                        ao_cancelar=cancelar, titulo="Ajustar as áreas clicáveis (cria uma cópia)")

        def excluir_imagem(self):
            lid = self._img_id()
            if not lid or not messagebox.askyesno("Excluir imagem", "Excluir esta imagem importada?", parent=self):
                return
            for arq in (os.path.join(PASTA_LAYOUTS, lid + ".json"), os.path.join(PASTA, "assets", lid + ".png")):
                try:
                    os.remove(arq)
                except OSError:
                    pass
            self.usar_imagem(None)

        def _registrar(self, nome, shapes, badge_xy, geom=None):
            tag = "p:" + nome
            if nome in self._badges_ov:
                badge_xy = self._badges_ov[nome]
            fundo = self.cv.create_rectangle(0, 0, 0, 0, fill="#101216", outline=BORDA,
                                             width=1, tags=(tag, "badge"))
            b = self.cv.create_text(badge_xy[0], badge_xy[1], text="", fill=VAZIO,
                                    font=("Segoe UI", 8), tags=(tag, "badge"))
            self.partes[nome] = {"shapes": shapes, "badge": b, "fundo": fundo}
            if self.modo_imagem:      # na foto o clique é detectado por geometria
                self.hotspots.append((nome, geom or []))
                return
            self.cv.tag_bind(tag, "<Button-1>", lambda e, n=nome: self.clicou(n, e, False))
            self.cv.tag_bind(tag, "<Button-3>", lambda e, n=nome: self.clicou(n, e, True))
            self.cv.tag_bind(tag, "<Enter>", lambda e, n=nome: self.hover(n, True))
            self.cv.tag_bind(tag, "<Leave>", lambda e, n=nome: self.hover(n, False))

        # ---- modo foto: detecção de clique e contornos que acendem
        def _hit(self, x, y):
            for nome, geoms in reversed(self.hotspots):
                for g in geoms:
                    if g[0] == "circ" and (x - g[1]) ** 2 + (y - g[2]) ** 2 <= g[3] ** 2:
                        return nome
                    if g[0] == "rect" and g[1] <= x <= g[3] and g[2] <= y <= g[4]:
                        return nome
                    if g[0] == "poly" and _ponto_em_poligono(x, y, g[1]):
                        return nome
            return None

        def _cv_clique(self, ev, direito):
            self._cv_mover(ev)                  # garante o estado de hover antes de decidir
            chave = self._seta_em(ev.x, ev.y)
            if chave and chave[1] == "centro":  # botão central: opções do clique L3 / R3
                self._menu_clique(chave[0], ev)
                return
            if chave:                           # clique numa seta: mapeia / limpa essa direção
                if direito:
                    self.limpar_direcao(*chave)
                else:
                    self.mapear_direcao(*chave)
                return
            if not self.modo_imagem:
                return
            nome = self._hit(ev.x, ev.y)
            if nome:
                self.clicou(nome, ev, direito)

        def _cv_mover(self, ev):
            grupo = self._grupo_em(ev.x, ev.y) if ev is not None else None
            mudou = grupo != self.grupo_hover
            self.grupo_hover = grupo
            chave = self._seta_em(ev.x, ev.y) if ev is not None else None
            if chave != self.seta_hover or mudou:
                self.seta_hover = chave
                self.atualizar_botoes_dir(self._ultimo_dirs)
                self._dica_seta(chave)
                if not self.modo_imagem:
                    self.cv.config(cursor="hand2" if chave else "")
            if not self.modo_imagem:
                return
            nome = None if chave or ev is None else self._hit(ev.x, ev.y)
            if nome != self.hover_nome:
                antigo, self.hover_nome = self.hover_nome, nome
                for n in (antigo, nome):
                    if n:
                        self._ring_aplicar(n)
            self.cv.config(cursor="hand2" if (nome or chave) else "")

        def _ring_aplicar(self, nome):
            d = self.partes.get(nome)
            if not d:
                return
            if self.modo_imagem and nome in PARTE_GRUPO:
                est = ("hidden", HOVER, 3)          # as setas já mostram o foco; sem anel em volta
            elif nome == self.parte_ativa:
                est = ("normal", HOVER, 4)
            elif nome == self.hover_nome:
                est = ("normal", HOVER, 3)
            elif nome in self.pressionados:
                est = ("normal", DESTAQUE, 4)
            else:
                est = ("hidden", HOVER, 3)
            for sh in d["shapes"]:
                self.cv.itemconfig(sh, state=est[0], outline=est[1], width=est[2])

        def _anel(self, tipo, *c):
            kw = dict(fill="", outline=HOVER, width=3, state="hidden")
            if tipo == "circ":
                return self.cv.create_oval(c[0] - c[2], c[1] - c[2], c[0] + c[2], c[1] + c[2], **kw)
            if tipo == "rect":
                return self.cv.create_rectangle(*c, **kw)
            return self.cv.create_polygon(c[0], **kw)

        # ---- conversão das unidades do desenho para a tela
        def _escala(self, bbox, area=(40, 36, 640, 400)):
            x0, y0, w, h = bbox
            ax, ay, aw, ah = area
            esc = min(aw / w, ah / h)
            self._T = (esc, ax + (aw - w * esc) / 2 - x0 * esc, ay + (ah - h * esc) / 2 - y0 * esc)

        def T(self, x, y):
            esc, ox, oy = self._T
            return ox + x * esc, oy + y * esc

        def R(self, v):
            return v * self._T[0]

        def F(self, alt, estilo="bold", fam="Segoe UI"):
            return (fam, max(6, int(alt * self._T[0] * 0.72)), estilo)

        def _flat(self, pts):
            out = []
            for x, y in pts:
                cx, cy = self.T(x, y)
                out += [cx, cy]
            return out

        def _recesso(self, cx, cy, r):
            self.cv.create_oval(cx - r, cy - r, cx + r, cy + r, fill="#1d2025",
                                outline="#3a3f48", width=1)

        def _dica(self):
            self.cv.create_text(self.cw / 2, self.ch - 12, fill=("#9aa0ad" if self.fundo_escuro else "#5f6368"),
                                font=("Segoe UI", 9),
                                text="Clique numa parte para mapear  ·  botão direito: opções  ·  "
                                     "as partes acendem quando você aperta o controle físico")

        # ---- peças
        def _decorar(self, lista, cxd):
            cv = self.cv
            for d in lista:
                k = d[0]
                if k == "texto":
                    _, x, y, txt, alt, cor, neg = d
                    cx, cy = self.T(x, y)
                    cv.create_text(cx, cy, text=txt, fill=cor, font=self.F(alt, "bold" if neg else "normal"))
                elif k == "ret":
                    _, x1, y1, x2, y2, fill = d
                    a, b = self.T(x1, y1)
                    c, e = self.T(x2, y2)
                    cv.create_rectangle(a, b, c, e, fill=fill, outline="")
                elif k == "oval":
                    _, x, y, r, fill, borda, larg = d
                    cx, cy = self.T(x, y)
                    rr = self.R(r)
                    cv.create_oval(cx - rr, cy - rr, cx + rr, cy + rr, fill=fill, outline=borda, width=larg)
                elif k == "poli_meia":
                    _, meia, fill, borda = d
                    curva = _catmull(_espelhar(meia, cxd), 8)
                    pts = [(curva[i], curva[i + 1]) for i in range(0, len(curva), 2)]
                    cv.create_polygon(self._flat(pts), fill=fill, outline=borda, width=2)
                elif k == "curva_esp":
                    _, pts, cor, larg = d
                    for lado in (pts, _esp(pts, cxd)):
                        curva = _curva_aberta(lado, 6)
                        cv.create_line(self._flat([(curva[i], curva[i + 1])
                                                   for i in range(0, len(curva), 2)]),
                                       fill=cor, width=larg)

        def _spec_poli(self, nome, pts, texto, alt):
            tag = "p:" + nome
            cpts = [self.T(x, y) for x, y in pts]
            xs = [x for x, _ in cpts]
            ys = [y for _, y in cpts]
            cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
            if nome in ("L1", "L2"):
                bad = (min(xs) - 34, cy)
            elif nome in ("R1", "R2"):
                bad = (max(xs) + 34, cy)
            else:
                bad = (cx, max(ys) - 13)
            if self.modo_imagem:
                shp = self._anel("poly", [c for pt in cpts for c in pt])
                self._registrar(nome, [shp], bad, [("poly", cpts)])
                return
            shp = self.cv.create_polygon(_catmull(cpts, 6), fill=BASE, outline=BORDA, width=2, tags=(tag,))
            if texto:
                self.cv.create_text(cx, cy, text=texto, fill=TXT, font=self.F(alt), tags=(tag,))
            self._registrar(nome, [shp], bad)

        def _spec_pequeno(self, p):
            nome = p["nome"]
            tag = "p:" + nome
            cx, cy = self.T(p["x"], p["y"])
            if p["forma"] == "ret":
                w2, h2 = self.R(p["w"]) / 2, self.R(p["h"]) / 2
                bad = (cx, cy - h2 - 12)
                if self.modo_imagem:
                    shp = self._anel("rect", cx - w2 - 3, cy - h2 - 3, cx + w2 + 3, cy + h2 + 3)
                    self._registrar(nome, [shp], bad, [("rect", cx - w2 - 4, cy - h2 - 4, cx + w2 + 4, cy + h2 + 4)])
                    return
                shp = self.cv.create_rectangle(cx - w2, cy - h2, cx + w2, cy + h2, fill=BASE,
                                               outline=BORDA, width=2, tags=(tag,))
            else:
                rr = self.R(p["r"])
                bad = (cx, cy + rr + 12)
                if self.modo_imagem:
                    shp = self._anel("circ", cx, cy, rr + 3)
                    self._registrar(nome, [shp], bad, [("circ", cx, cy, rr + 4)])
                    return
                shp = self.cv.create_oval(cx - rr, cy - rr, cx + rr, cy + rr, fill=BASE,
                                          outline=BORDA, width=2, tags=(tag,))
                self.cv.create_text(cx, cy, text=p.get("texto", ""), fill=p.get("cor", TXT),
                                    font=self.F(p["r"] * 1.1, "bold", "Segoe UI Symbol"), tags=(tag,))
            self._registrar(nome, [shp], bad)

        def _spec_dpad(self, d):
            tag = "p:DPAD"
            x, y, a, e = d["x"], d["y"], d["arm"], d["esp"]
            retas = {"cima": (x - e / 2, y - a, x + e / 2, y - e / 2),
                     "baixo": (x - e / 2, y + e / 2, x + e / 2, y + a),
                     "esquerda": (x - a, y - e / 2, x - e / 2, y + e / 2),
                     "direita": (x + e / 2, y - e / 2, x + a, y + e / 2),
                     "centro": (x - e / 2, y - e / 2, x + e / 2, y + e / 2)}
            cx, cy = self.T(x, y)
            bad = (cx, cy + self.R(max(d.get("rec", 0), d.get("baixo", a))) + 12)
            if self.modo_imagem:
                q1, r1 = self.T(x - a, y - a)
                q2, r2 = self.T(x + a, y + a)
                anel = self._anel("rect", q1, r1, q2, r2)
                for k, (x1, y1, x2, y2) in retas.items():
                    if k != "centro":
                        i1, j1 = self.T(x1, y1)
                        i2, j2 = self.T(x2, y2)
                        i = self._anel("rect", i1, j1, i2, j2)
                        self.cv.itemconfig(i, outline=DESTAQUE)
                        self.dpad_rects[k] = i
                self._registrar("DPAD", [anel], bad, [("rect", q1, r1, q2, r2)])
                return
            if d.get("rec"):
                self._recesso(cx, cy, self.R(d["rec"]))
            ids = []
            for k, (x1, y1, x2, y2) in retas.items():
                a1, b1 = self.T(x1, y1)
                a2, b2 = self.T(x2, y2)
                i = self.cv.create_rectangle(a1, b1, a2, b2, fill=BASE, outline=BORDA, width=2, tags=(tag,))
                ids.append(i)
                if k != "centro":
                    self.dpad_rects[k] = i
            self._registrar("DPAD", ids, bad)

        def _spec_faces(self, f):
            x, y, dx, dy, r = f["x"], f["y"], f["dx"], f["dy"], f["r"]
            if f.get("rec") and not self.modo_imagem:
                cx, cy = self.T(x, y)
                self._recesso(cx, cy, self.R(f["rec"]))
            if f.get("estilo") == "xbox":
                itens = [("TRIANGLE", x, y - dy, "Y", "#f2c744"), ("CIRCLE", x + dx, y, "B", "#ef6a5a"),
                         ("CROSS", x, y + dy, "A", "#6fd36f"), ("SQUARE", x - dx, y, "X", "#5d9cff")]
                fam = "Segoe UI"
            else:
                itens = [("TRIANGLE", x, y - dy, "△", "#4cc9a0"), ("CIRCLE", x + dx, y, "○", "#ef6a7c"),
                         ("CROSS", x, y + dy, "✕", "#6c9bff"), ("SQUARE", x - dx, y, "□", "#e59ad3")]
                fam = "Segoe UI Symbol"
            if f.get("pos"):
                itens = [(n, f["pos"][n][0], f["pos"][n][1], sm, co) for n, _, _, sm, co in itens]
            rr = self.R(r)
            for nome, px, py, simbolo, cor in itens:
                cx, cy = self.T(px, py)
                tag = "p:" + nome
                if f.get("estilo") == "xbox":
                    off = {"TRIANGLE": (rr + 22, -rr * 0.5), "CIRCLE": (rr + 22, 0),
                           "CROSS": (0, rr + 12), "SQUARE": (-rr - 22, 0)}[nome]
                else:
                    off = {"TRIANGLE": (0, -rr - 12), "CIRCLE": (rr + 22, 0),
                           "CROSS": (0, rr + 12), "SQUARE": (-rr * 0.95, -rr - 14)}[nome]
                bad = (cx + off[0], cy + off[1])
                if self.modo_imagem:
                    shp = self._anel("circ", cx, cy, rr + 3)
                    self._registrar(nome, [shp], bad, [("circ", cx, cy, rr + 3)])
                    continue
                shp = self.cv.create_oval(cx - rr, cy - rr, cx + rr, cy + rr, fill=BASE, outline=BORDA,
                                          width=2, tags=(tag,))
                self.cv.create_text(cx, cy, text=simbolo, fill=cor, font=self.F(r * 1.15, "bold", fam),
                                    tags=(tag,))
                self._registrar(nome, [shp], bad)

        def _spec_sticks(self, st):
            for nome, (x, y) in (("LSTICK", st["L"]), ("RSTICK", st["R"])):
                cx, cy = self.T(x, y)
                rb, rc = self.R(st["base"]), self.R(st["cap"])
                tag = "p:" + nome
                if self.modo_imagem:
                    anel = self._anel("circ", cx, cy, rb)
                    rm = rc * 0.5          # marcador que acompanha o analógico
                    dot = self.cv.create_oval(cx - rm, cy - rm, cx + rm, cy + rm, fill="",
                                              outline=DESTAQUE, width=2)
                    self.sticks[nome] = (cx, cy, dot, rm, max(4.0, rb * 0.32))
                    self._registrar(nome, [anel], (cx, cy + rb + 14), [("circ", cx, cy, rb)])
                    continue
                self._recesso(cx, cy, rb * 1.08)
                base = self.cv.create_oval(cx - rb, cy - rb, cx + rb, cy + rb, fill="#202329",
                                           outline=BORDA, width=2, tags=(tag,))
                dot = self.cv.create_oval(cx - rc, cy - rc, cx + rc, cy + rc, fill=BASE,
                                          outline=BORDA, width=2, tags=(tag,))
                self.sticks[nome] = (cx, cy, dot, rc, max(4.0, rb - rc - 2))
                self._registrar(nome, [base, dot], (cx, cy + rb + 14))

        def _desenhar_spec(self, sp):
            cv = self.cv
            if sp.get("foto") and sp.get("alternativa") and not os.path.exists(caminho_asset(sp["foto"])):
                sp = sp["alternativa"]
            self._escala(sp["bbox"], sp.get("area", (40, 36, 640, 400)))
            x0, y0, w, h = sp["bbox"]
            cxd = x0 + w / 2.0
            self.cw, self.ch = sp.get("canvas_w", 720), sp.get("canvas_h", 470)
            cv.config(width=self.cw, height=self.ch)
            # controle preto -> fundo claro; controle branco -> fundo escuro (contraste)
            self.fundo_escuro = bool(sp.get("claro"))
            cv.config(bg=("#2a2d34" if self.fundo_escuro else "#d9dce3"))
            # foto real, se o arquivo existir; senão cai no desenho
            caminho = caminho_asset(sp["foto"]) if sp.get("foto") else None
            if caminho and os.path.exists(caminho):
                try:
                    self._img = tk.PhotoImage(file=caminho)
                    self.modo_imagem = True
                except tk.TclError:
                    self.modo_imagem = False
            self.cor_leg = "#4b515c" if sp.get("claro") else VAZIO
            if self.modo_imagem:
                ox, oy = self.T(x0, y0)
                cv.create_image(ox, oy, anchor="nw", image=self._img)
                self._badges_ov = {n: self.T(*xy) for n, xy in sp.get("badges", {}).items()}
            else:
                self._badges_ov = {}
                if "meia" in sp:
                    curva = _catmull(_espelhar(sp["meia"], cxd), 8)
                else:
                    curva = _catmull(sp["corpo"], 4)
                flat = self._flat([(curva[i], curva[i + 1]) for i in range(0, len(curva), 2)])
                cv.create_polygon(flat, fill=sp["cor"], outline=BORDA, width=2)
                cv.create_polygon(_encolher(flat, 0.955, self.T(cxd, y0 + h / 2.0)),
                                  fill=sp["realce"], outline="")
                for pts, fill, borda in sp.get("placas", []):
                    cpts = [self.T(x, y) for x, y in pts]
                    cv.create_polygon(_catmull(cpts, 6), fill=fill, outline=borda, width=1)
                self._decorar(sp.get("decor", []), cxd)
            for nome, pts, texto, alt in sp.get("poligonos", []):
                self._spec_poli(nome, pts, texto, alt)
            self._spec_dpad(sp["dpad"])
            self._spec_faces(sp["faces"])
            self._spec_sticks(sp["sticks"])
            for pq in sp.get("pequenos", []):
                self._spec_pequeno(pq)
            if not self.modo_imagem:
                self._decorar(sp.get("decor2", []), cxd)
            self._dica()

        # ------------------------------------------------ destaque e rótulos
        def hover(self, nome, entrou):
            self.cv.config(cursor="hand2" if entrou else "")
            if nome == self.parte_ativa:
                return
            for s in self.partes[nome]["shapes"]:
                self.cv.itemconfig(s, outline=HOVER if entrou else BORDA)

        def marcar_ativa(self, nome):
            if self.modo_imagem:
                antigo, self.parte_ativa = self.parte_ativa, nome
                for n in (antigo, nome):
                    if n:
                        self._ring_aplicar(n)
                return
            if self.parte_ativa and self.parte_ativa in self.partes:
                for s in self.partes[self.parte_ativa]["shapes"]:
                    self.cv.itemconfig(s, outline=BORDA, width=2)
            self.parte_ativa = nome
            if nome and nome in self.partes:
                for s in self.partes[nome]["shapes"]:
                    self.cv.itemconfig(s, outline=HOVER, width=4)

        def _idx_botao(self, nome):
            return ",".join(str(i) for i in sorted(
                int(k) for k, v in self.sc["botoes"].items() if v == nome))

        def _txt_combo(self, nome):
            fs = fontes_combo(self.sc.get("combos", {}).get(nome))
            return "+".join(str(f["indice"]) if f["tipo"] == "botao" else fonte_curta(f) for f in fs)

        def texto_parte(self, nome):
            c = self.sc
            if nome in BOTOES_SIMPLES:
                return " · ".join(t for t in (self._idx_botao(nome), self._txt_combo(nome)) if t)
            if nome in ("L2", "R2"):
                p = []
                b = self._idx_botao(nome)
                e = c["eixos"].get(nome.lower())
                if b:
                    p.append("botão " + b)
                if self._txt_combo(nome):
                    p.append("combo " + self._txt_combo(nome))
                if e is not None:
                    p.append("eixo %d" % e)
                return " / ".join(p)
            g = PARTE_GRUPO[nome]
            n = sum(1 for k in DIRECOES if c["direcoes"].get(g, {}).get(k))
            partes = ["%d/4 dir." % n] if n else []
            if g != "dpad":
                b3 = self._idx_botao("L3" if g == "lstick" else "R3")
                if b3:
                    partes.append(("L3:" if g == "lstick" else "R3:") + b3)
            return "  ".join(partes)

        def atualizar_rotulos(self):
            self.atualizar_botoes_dir()
            nomes_curtos = {"LSTICK": "Analóg. esq.", "RSTICK": "Analóg. dir.", "DPAD": "D-pad"}
            for nome, d in self.partes.items():
                t = self.texto_parte(nome)
                if self.modo_imagem:    # na foto não há texto nas peças: o rótulo diz qual é
                    curto = nomes_curtos.get(nome) or self.rot(nome).split(" (")[0]
                    txt = "%s: %s" % (curto, t or "—")
                else:
                    txt = t or "não mapeado"
                self.cv.itemconfig(d["badge"], text=txt, fill=OKC if t else VAZIO)
                caixa = self.cv.bbox(d["badge"])
                if caixa:
                    self.cv.coords(d["fundo"], caixa[0] - 4, caixa[1] - 1, caixa[2] + 4, caixa[3] + 1)

        def atualizar_visual(self, est):
            ativos = est["botoes"]
            self._ultimo_dirs = est.get("dirs")
            self._ultimo_ativos = est["botoes"]
            self.atualizar_botoes_dir(self._ultimo_dirs)
            if self.modo_imagem:
                novos = {n for n in self.partes if n in BOTOES_SIMPLES and n in ativos}
                for n in ("L2", "R2"):
                    if n in self.partes and est[n.lower()] > 0.15:
                        novos.add(n)
                for n, b3 in (("LSTICK", "L3"), ("RSTICK", "R3")):
                    if n in self.partes and b3 in ativos:
                        novos.add(n)
                x, y = est["dpad"]
                ligados = {"cima": y > 0, "baixo": y < 0, "esquerda": x < 0, "direita": x > 0}
                for k, i in self.dpad_rects.items():
                    self.cv.itemconfig(i, state="normal" if ligados[k] else "hidden")
                for nome, (cx, cy, dot, rc, tr) in self.sticks.items():
                    pf = "l" if nome == "LSTICK" else "r"
                    dx, dy = est[pf + "x"] * tr, est[pf + "y"] * tr
                    self.cv.coords(dot, cx + dx - rc, cy + dy - rc, cx + dx + rc, cy + dy + rc)
                mudou = novos ^ self.pressionados
                self.pressionados = novos
                for n in mudou:
                    self._ring_aplicar(n)
                return
            for nome, d in self.partes.items():
                if nome in BOTOES_SIMPLES:
                    self.cv.itemconfig(d["shapes"][0], fill=DESTAQUE if nome in ativos else BASE)
                elif nome in ("L2", "R2"):
                    self.cv.itemconfig(d["shapes"][0],
                                       fill=misturar(BASE, DESTAQUE, est[nome.lower()]))
            x, y = est["dpad"]
            ligados = {"cima": y > 0, "baixo": y < 0, "esquerda": x < 0, "direita": x > 0}
            for k, i in self.dpad_rects.items():
                self.cv.itemconfig(i, fill=DESTAQUE if ligados[k] else BASE)
            for nome, (cx, cy, dot, rc, tr) in self.sticks.items():
                p = "l" if nome == "LSTICK" else "r"
                dx, dy = est[p + "x"] * tr, est[p + "y"] * tr
                self.cv.coords(dot, cx + dx - rc, cy + dy - rc, cx + dx + rc, cy + dy + rc)
                self.cv.itemconfig(dot, fill=DESTAQUE if ("L3" if p == "l" else "R3") in ativos else BASE)

        def atualizar_emu(self):
            if self.slot.ativo and self.emulando:
                self.var_emu.set("● ATIVO - o Windows enxerga: %s" %
                                 FAMILIAS[familia_de(self.sc)]["nome"])
                self.lbl_emu.config(fg="#188038")
                self.btn_emu.config(text="Desativar este controle virtual")
            elif self.slot.ativo:
                self.var_emu.set("◐ Ativando... (aguardando o controle físico)")
                self.lbl_emu.config(fg="#b06000")
                self.btn_emu.config(text="Desativar este controle virtual")
            else:
                self.var_emu.set("○ DESLIGADO - nenhum controle virtual criado")
                self.lbl_emu.config(fg="#5f6368")
                self.btn_emu.config(text="Ativar este controle virtual")

        # ------------------------------------------------ dispositivos / tipo
        def atualizar_dispositivos(self, lista):
            self.dispositivos = lista
            valores = ["%d - %s" % (i, n) for i, n in lista]
            self.cb_disp.config(values=valores)
            atual = self.sc["joystick"]
            nome = next((n for i, n in lista if i == atual), None)
            self.cb_disp.set("%d - %s" % (atual, nome) if nome else "%d - (não conectado)" % atual)

        def _mudou_disp(self, _=None):
            try:
                self.sc["joystick"] = int(self.cb_disp.get().split(" - ")[0])
            except ValueError:
                return
            self.slot.joy = None
            self.slot._ultima_busca = 0.0
            salvar_config(self.app.cfg)

        def _mudou_tipo(self, _=None):
            escolhido = self.cb_tipo.get()
            for k, v in TIPOS.items():
                if v["nome"] == escolhido:
                    self.sc["tipo"] = k
            salvar_config(self.app.cfg)
            self.redesenhar()
            self.atualizar_emu()
            self.app.atualizar_titulo(self)

        # ------------------------------------------------ cliques e menus
        def popup(self, menu, ev):
            try:
                menu.tk_popup(ev.x_root, ev.y_root)
            finally:
                menu.grab_release()

        def clicou(self, nome, ev, direito):
            menu = tk.Menu(self, tearoff=0)
            if nome in BOTOES_SIMPLES:
                rot = self.rot(nome)
                seq = [("botao", nome, "Aperte no controle físico o botão que será: %s" % rot)]
                if not direito:
                    self.iniciar_sequencia(seq)
                    return
                menu.add_command(label="Mapear %s" % rot, command=lambda: self.iniciar_sequencia(seq))
                menu.add_command(label="Mapear %s com 2 entradas ao mesmo tempo (combo)" % rot,
                                 command=lambda: self.mapear_combo(nome))
                menu.add_separator()
                menu.add_command(label="Limpar", command=lambda: self.limpar("botao", nome))
                if nome in self.sc["combos"]:
                    menu.add_command(label="Limpar combo (%s)" % self._txt_combo(nome),
                                     command=lambda: self.limpar("combo", nome))
            elif nome in ("L2", "R2"):
                chave, rot = nome.lower(), self.rot(nome)
                menu.add_command(label="Mapear %s como botão (aperte o gatilho)" % rot,
                                 command=lambda: self.iniciar_sequencia(
                                     [("botao", nome, "Aperte o gatilho %s no controle físico" % rot)]))
                menu.add_command(label="Mapear %s como gatilho analógico (puxe até o fim)" % rot,
                                 command=lambda: self.iniciar_sequencia(
                                     [("eixo", chave, "Puxe o gatilho %s até o fim" % rot)]))
                menu.add_command(label="Mapear %s com 2 entradas ao mesmo tempo (combo)" % rot,
                                 command=lambda: self.mapear_combo(nome))
                menu.add_separator()
                menu.add_command(label="Limpar botão", command=lambda: self.limpar("botao", nome))
                menu.add_command(label="Limpar eixo", command=lambda: self.limpar("eixo", chave))
                if nome in self.sc["combos"]:
                    menu.add_command(label="Limpar combo (%s)" % self._txt_combo(nome),
                                     command=lambda: self.limpar("combo", nome))
            else:  # D-pad e analógicos: direção por direção
                g = PARTE_GRUPO[nome]
                for k in DIRECOES:
                    menu.add_command(label="Mapear %s" % k, command=lambda k=k: self.mapear_direcao(g, k))
                menu.add_separator()
                menu.add_command(label="Mapear as 4 direções em sequência",
                                 command=lambda: self.mapear_todas(g))
                if g != "dpad":
                    b3 = "L3" if g == "lstick" else "R3"
                    menu.add_command(label="Mapear o clique (%s)" % b3,
                                     command=lambda: self.mapear_clique(b3))
                menu.add_separator()
                menu.add_command(label="Limpar as 4 direções", command=lambda: self.limpar_grupo(g))
                if g != "dpad":
                    menu.add_command(label="Limpar analógico (direções e clique)",
                                     command=lambda: self.limpar_stick(g))
            self.popup(menu, ev)

        # ------------------------------------------------ captura
        def iniciar_sequencia(self, lista):
            self.cancelar_timer()
            self._set_dir_ativa(None)
            self.sequencia = list(lista)
            self.excluir = set()
            self._primeiro_passo = True
            self.proximo_passo()

        def proximo_passo(self):
            if not self.sequencia:
                self.excluir = set()
                return
            tipo, chave, instrucao = self.sequencia.pop(0)
            if not self.slot.iniciar_captura(tipo, chave, excluir=self.excluir,
                                             novo_repouso=self._primeiro_passo):
                self.sequencia = []
                messagebox.showinfo("Emulador de Controles", "Conecte o controle físico primeiro.")
                return
            self._primeiro_passo = False
            if tipo == "botao" and chave in ("L3", "R3"):
                parte = "LSTICK" if chave == "L3" else "RSTICK"
            elif tipo == "eixo":
                parte = PARTE_DO_EIXO[chave]
            elif tipo == "direcao":
                parte = GRUPO_PARTE[chave.split(".")[0]]
            else:
                parte = chave
            self._set_dir_ativa(chave if tipo == "direcao" else None,
                                centro=(PARTE_GRUPO[parte] if tipo == "botao" and chave in ("L3", "R3") else None))
            self.marcar_ativa(parte)
            self.var_msg.set(instrucao + "   (10 s)")
            self.timer_captura = self.after(10000, self.timeout_captura)

        def cancelar_timer(self):
            if self.timer_captura:
                self.after_cancel(self.timer_captura)
                self.timer_captura = None

        def timeout_captura(self):
            self.timer_captura = None
            self.slot.cancelar_captura()
            self.sequencia = []
            self.excluir = set()
            self._set_dir_ativa(None)
            self.marcar_ativa(None)
            self.var_msg.set("Tempo esgotado. Clique de novo na parte do controle para mapear.")

        def aplicar_captura(self, tipo, chave, idx):
            self.cancelar_timer()
            aviso = ""
            if tipo == "botao":
                anterior = self.sc["botoes"].get(str(idx))
                if anterior and anterior != chave:
                    aviso = " (esse botão era %s)" % self.rot(anterior)
                for k in [k for k, v in self.sc["botoes"].items() if v == chave]:
                    del self.sc["botoes"][k]
                self.sc["botoes"][str(idx)] = chave
                for g in GRUPOS:       # botão usado como direção não pode ser também outro botão
                    for k, f in self.sc["direcoes"][g].items():
                        if f and f.get("tipo") == "botao" and f["indice"] == idx:
                            self.sc["direcoes"][g][k] = None
                            aviso += " (saiu da direção %s do %s)" % (k, ROT_GRUPO[g])
            elif tipo == "combo":
                self.sc["combos"][chave] = list(idx)
                usados = set()
                for f in idx:
                    if f["tipo"] == "botao" and str(f["indice"]) in self.sc["botoes"]:
                        usados.add(self.rot(self.sc["botoes"][str(f["indice"])]))
                    for g in GRUPOS:
                        for k, fd in self.sc["direcoes"][g].items():
                            if fd and chave_fonte(fd) == chave_fonte(f):
                                usados.add("%s %s" % (ROT_GRUPO[g], k))
                usados = sorted(usados)
                if usados:
                    aviso = (" — eles também são %s; juntos acionam só %s"
                             % (", ".join(usados), self.rot(chave)))
            elif tipo == "eixo":
                self.sc["eixos"][chave] = idx
                self.excluir.add(idx)
            elif tipo == "direcao":
                g, k = chave.split(".")
                if idx["tipo"] == "botao":
                    anterior = self.sc["botoes"].pop(str(idx["indice"]), None)
                    if anterior:
                        aviso = " (esse botão era %s e foi trocado)" % self.rot(anterior)
                self.sc["direcoes"][g][k] = idx
            salvar_config(self.app.cfg)
            self._set_dir_ativa(None)
            self.atualizar_rotulos()
            self.marcar_ativa(None)
            if tipo == "direcao":
                desc = fonte_longa(idx)
            elif tipo == "combo":
                desc = "combo %s = %s" % (self.rot(chave), " + ".join(fonte_longa(f) for f in idx))
            else:
                desc = "índice %d" % idx
            self.var_msg.set("Mapeado! (%s)%s. Salvo automaticamente." % (desc, aviso))
            if self.sequencia:
                self.after(450, self.proximo_passo)
            else:
                self.excluir = set()

        # ------------------------------------------------ limpar / ajustes
        def limpar(self, tipo, chave):
            if tipo == "botao":
                for k in [k for k, v in self.sc["botoes"].items() if v == chave]:
                    del self.sc["botoes"][k]
            elif tipo == "eixo":
                self.sc["eixos"][chave] = None
            elif tipo == "combo":
                self.sc["combos"].pop(chave, None)
            salvar_config(self.app.cfg)
            self.atualizar_rotulos()

        def limpar_stick(self, g):
            for k in DIRECOES:
                self.sc["direcoes"][g][k] = None
            self.limpar("botao", "L3" if g == "lstick" else "R3")

        def alternar(self):
            self.slot.ativo = not self.slot.ativo
            self.atualizar_emu()

        def restaurar(self):
            if messagebox.askyesno("Restaurar padrão", "Voltar o mapeamento deste controle ao padrão?"):
                for k in ("botoes", "eixos", "direcoes", "combos", "zona_morta", "faixa_gatilhos"):
                    self.sc[k] = copiar(SLOT_PADRAO[k])
                salvar_config(self.app.cfg)
                self.atualizar_rotulos()
                self.var_faixa.set(self.sc["faixa_gatilhos"])
                self.var_zm.set("%.2f" % self.sc["zona_morta"])
                self.var_msg.set("Mapeamento restaurado.")

        def _mudou_zm(self, valor):
            self.sc["zona_morta"] = round(float(valor), 2)
            self.var_zm.set("%.2f" % self.sc["zona_morta"])

        def _mudou_faixa(self, _=None):
            self.sc["faixa_gatilhos"] = self.var_faixa.get()
            salvar_config(self.app.cfg)

        # ------------------------------------------------ mensagens da thread
        def tratar(self, msg):
            tipo = msg[0]
            if tipo == "status":
                self.var_ctrl.set(msg[2] or "Nenhum controle físico encontrado neste índice (conecte o USB)")
            elif tipo == "ao_vivo":
                self.var_vivo.set(msg[2])
            elif tipo == "capturado":
                self.aplicar_captura(msg[2], msg[3], msg[4])
            elif tipo == "emulacao":
                self.emulando = bool(msg[2])
                self.atualizar_emu()
            elif tipo == "aviso":
                self.var_msg.set(msg[2])
            elif tipo == "erro":
                self.atualizar_emu()
                messagebox.showerror("Emulador de Controles", msg[2])

    # ============================================================ janela principal
    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title("Emulador de Controles")
            self.resizable(False, False)
            self.cfg = carregar_config()
            self.fila = queue.Queue(maxsize=2000)
            self.motor = Motor(self.cfg, self.fila)
            self.paineis = {}
            self.dispositivos = []
            self.perfil_atual = self.cfg["perfil"]
            self.jogo_detectado, self._ignorar_auto = None, None
            self._sem_caminho = set()
            if self.cfg.get("perfil_automatico", True):     # jogo já aberto ao iniciar
                alvo = escolher_perfil_automatico(self.cfg, listar_processos())
                if alvo:
                    self.perfil_atual, self.jogo_detectado = alvo
                    self.cfg["controles"] = self.cfg["perfis"][alvo[0]]["controles"]

            barra = ttk.Frame(self)
            barra.grid(row=0, column=0, sticky="ew", padx=8, pady=(6, 0))
            ttk.Button(barra, text="＋ Adicionar controle", command=self.adicionar).grid(row=0, column=0)
            ttk.Button(barra, text="Remover controle atual", command=self.remover).grid(row=0, column=1, padx=6)
            self.var_perfil_auto = tk.BooleanVar(value=self.cfg.get("perfil_automatico", True))
            self.var_auto = tk.BooleanVar(value=self.cfg.get("ativar_ao_abrir", True))
            ttk.Checkbutton(barra, text="Ativar ao abrir",
                            variable=self.var_auto, command=self._mudou_auto
                            ).grid(row=0, column=2, padx=(12, 6))
            ttk.Checkbutton(barra, text="Trocar de perfil ao abrir o jogo",
                            variable=self.var_perfil_auto, command=self._mudou_perfil_auto
                            ).grid(row=0, column=3, padx=6)
            # ---- perfis (um conjunto de mapeamentos por jogo)
            perf = ttk.Frame(self)
            perf.grid(row=1, column=0, sticky="ew", padx=8, pady=(6, 0))
            ttk.Label(perf, text="Perfil:").grid(row=0, column=0)
            self.cb_perfil = ttk.Combobox(perf, width=18, state="readonly")
            self.cb_perfil.grid(row=0, column=1, padx=6)
            self.cb_perfil.bind("<<ComboboxSelected>>", self._escolheu_perfil)
            for col, (txt, cmd, larg) in enumerate((("Novo", self.novo_perfil, 6), ("Duplicar", self.duplicar_perfil, 8),
                                                    ("Renomear", self.renomear_perfil, 9),
                                                    ("Excluir", self.excluir_perfil, 7),
                                                    ("Jogos…", self.gerenciar_jogos, 7)), start=2):
                ttk.Button(perf, text=txt, width=larg, command=cmd).grid(row=0, column=col, padx=1)
            self.var_perfil_msg = tk.StringVar()
            ttk.Button(perf, text="▶ Jogar", width=9, command=self.abrir_jogo_do_perfil
                       ).grid(row=0, column=7, padx=(8, 0))
            self.nb = ttk.Notebook(self)
            self.nb.grid(row=2, column=0, padx=4, pady=4)

            for sc in self.cfg["controles"]:
                self._criar_painel(sc, self.var_auto.get())
            self._atualizar_perfis_ui()
            self.motor.start()
            self.after(2000, self._verificar_jogos)
            self.protocol("WM_DELETE_WINDOW", self.fechar)
            self.after(40, self.processar_fila)
            if minimizado:
                self.iconify()

        def titulo(self, painel):
            return "%s · %s" % (painel.sc["nome"], TIPOS[painel.sc["tipo"]]["curto"])

        def atualizar_titulo(self, painel):
            self.nb.tab(painel, text=self.titulo(painel))

        def _criar_painel(self, sc, ativo, slot=None):
            if slot is None:
                slot = self.motor.adicionar_slot(sc, ativo)
            else:
                slot.trocar_config(sc)
            painel = Painel(self, self.nb, sc, slot)
            self.paineis[slot.uid] = painel
            self.nb.add(painel, text=self.titulo(painel))
            if self.dispositivos:
                painel.atualizar_dispositivos(self.dispositivos)
            if slot.virtual is not None or slot.joy is not None:
                slot.reemitir()
            return painel

        def adicionar(self):
            n = len(self.cfg["controles"]) + 1
            usados = {sc["joystick"] for sc in self.cfg["controles"]}
            livre = next((i for i in range(16) if i not in usados), 0)
            sc = novo_slot(n, tipo="x360", joystick=livre)
            self.cfg["controles"].append(sc)
            salvar_config(self.cfg)
            painel = self._criar_painel(sc, False)
            self.nb.select(painel)

        def remover(self):
            if len(self.paineis) <= 1:
                messagebox.showinfo("Emulador de Controles", "É preciso manter pelo menos um controle.")
                return
            atual = self.nb.select()
            painel = next((p for p in self.paineis.values() if str(p) == str(atual)), None)
            if painel is None:
                return
            if not messagebox.askyesno("Remover", "Remover \"%s\"?" % painel.sc["nome"]):
                return
            self.motor.remover_slot(painel.uid)
            self.cfg["controles"].remove(painel.sc)
            salvar_config(self.cfg)
            self.nb.forget(painel)
            del self.paineis[painel.uid]
            painel.destroy()

        # ------------------------------------------------ perfis por jogo
        def _texto_status_perfil(self):
            if self.jogo_detectado:
                t = "Auto: %s" % self.jogo_detectado
            else:
                jogos = self.cfg["perfis"][self.perfil_atual].get("jogos", [])
                t = ("Jogos: " + ", ".join(jogos)) if jogos else "Sem jogo vinculado"
            return t if len(t) <= 22 else t[:21] + "…"

        def _atualizar_perfis_ui(self):
            self.cb_perfil["values"] = list(self.cfg["perfis"])
            self.cb_perfil.set(self.perfil_atual)
            self.var_perfil_msg.set(self._texto_status_perfil())
            self.title("Emulador de Controles — Perfil: %s%s" % (
                self.perfil_atual, " (automático: %s)" % self.jogo_detectado if self.jogo_detectado else ""))

        def _mudou_perfil_auto(self):
            self.cfg["perfil_automatico"] = bool(self.var_perfil_auto.get())
            salvar_config(self.cfg)

        def trocar_perfil(self, nome, jogo=None):
            """Ativa o perfil. Os controles virtuais do MESMO tipo são mantidos (o jogo aberto não
            percebe a troca); só os de tipo diferente são recriados."""
            if nome not in self.cfg["perfis"]:
                return
            self.jogo_detectado = jogo
            if nome == self.perfil_atual:
                self._atualizar_perfis_ui()
                return
            antigos = list(self.paineis.values())
            novos = self.cfg["perfis"][nome]["controles"]
            reaproveitar = {}                      # índice -> slot que continua vivo
            for i, sc in enumerate(novos):
                if i < len(antigos) and familia_de(antigos[i].sc) == familia_de(sc):
                    reaproveitar[i] = antigos[i].slot
            trocou_tipo = any(i not in reaproveitar and i < len(antigos) and antigos[i].slot.virtual is not None
                              for i in range(len(novos)))
            for i, pn in enumerate(antigos):
                pn.cancelar_timer()
                if reaproveitar.get(i) is not pn.slot:
                    self.motor.remover_slot(pn.uid)
                self.nb.forget(pn)
                pn.destroy()
            self.paineis.clear()
            self.perfil_atual = nome
            self.cfg["controles"] = novos
            for i, sc in enumerate(novos):
                ativo = antigos[i].slot.ativo if i < len(antigos) else self.var_auto.get()
                self._criar_painel(sc, ativo, slot=reaproveitar.get(i))
            if self.paineis:
                primeiro = next(iter(self.paineis.values()))
                self.nb.select(primeiro)
                if trocou_tipo and jogo:
                    primeiro.var_msg.set("O tipo de controle virtual mudou com o jogo já aberto. Se ele não "
                                         "reconhecer o controle, feche e abra o jogo de novo.")
            self._atualizar_perfis_ui()

        def _ir_para_manual(self, nome):
            """O usuário escolheu o perfil (vale também enquanto um jogo automático está aberto)."""
            if self.jogo_detectado:
                self._ignorar_auto = self.perfil_atual
            self.cfg["perfil"] = nome
            salvar_config(self.cfg)
            self.trocar_perfil(nome)

        def _escolheu_perfil(self, _ev=None):
            nome = self.cb_perfil.get()
            if nome != self.perfil_atual:
                self._ir_para_manual(nome)

        def _verificar_jogos(self):
            try:
                if self.var_perfil_auto.get() and not any(pn.timer_captura for pn in self.paineis.values()):
                    procs = listar_processos()
                    if self._ignorar_auto and not jogo_em_execucao(
                            self.cfg["perfis"].get(self._ignorar_auto, {}), procs):
                        self._ignorar_auto = None
                    alvo = escolher_perfil_automatico(self.cfg, procs, self._ignorar_auto)
                    if alvo:
                        if alvo[0] != self.perfil_atual or alvo[1] != self.jogo_detectado:
                            self.trocar_perfil(alvo[0], alvo[1])
                    elif self.jogo_detectado:                 # o jogo fechou: volta ao perfil escolhido
                        self.trocar_perfil(self.cfg["perfil"])
                jogo = self.jogo_detectado
                pf = self.cfg["perfis"].get(self.perfil_atual)
                if jogo and pf is not None and not pf["abrir"].get(jogo) and jogo not in self._sem_caminho:
                    achado = caminho_do_programa(jogo)       # só lê quando o jogo está aberto
                    if achado:
                        pf["abrir"][jogo] = achado
                        salvar_config(self.cfg)
                    else:
                        self._sem_caminho.add(jogo)
            except Exception:
                pass
            self.after(2000, self._verificar_jogos)

        def _pedir_nome(self, titulo, inicial=""):
            while True:
                nome = simpledialog.askstring("Perfil", titulo, initialvalue=inicial, parent=self)
                if nome is None:
                    return None
                nome = nome.strip()
                if not nome:
                    continue
                if nome in self.cfg["perfis"]:
                    messagebox.showwarning("Perfil", "Já existe um perfil com esse nome.", parent=self)
                    inicial = nome
                    continue
                return nome

        def novo_perfil(self):
            nome = self._pedir_nome("Nome do novo perfil (por exemplo, o nome do jogo):")
            if nome:
                self.cfg["perfis"][nome] = {"jogos": [], "abrir": {}, "controles": [novo_slot(1)]}
                self._ir_para_manual(nome)

        def duplicar_perfil(self):
            atual = self.perfil_atual
            nome = self._pedir_nome("Nome da cópia de “%s”:" % atual, "Cópia de %s" % atual)
            if nome:
                self.cfg["perfis"][nome] = {"jogos": [], "abrir": {},
                                        "controles": copiar(self.cfg["perfis"][atual]["controles"])}
                self._ir_para_manual(nome)

        def renomear_perfil(self):
            velho = self.perfil_atual
            nome = self._pedir_nome("Novo nome para “%s”:" % velho, velho)
            if not nome:
                return
            self.cfg["perfis"] = {(nome if k == velho else k): v for k, v in self.cfg["perfis"].items()}
            self.perfil_atual = nome
            if self.cfg["perfil"] == velho:
                self.cfg["perfil"] = nome
            if self._ignorar_auto == velho:
                self._ignorar_auto = nome
            salvar_config(self.cfg)
            self._atualizar_perfis_ui()

        def excluir_perfil(self):
            nome = self.perfil_atual
            if len(self.cfg["perfis"]) <= 1:
                messagebox.showinfo("Perfil", "É preciso manter pelo menos um perfil.", parent=self)
                return
            if not messagebox.askyesno("Excluir perfil", "Excluir o perfil “%s” e todos os mapeamentos dele?" % nome,
                                       parent=self):
                return
            del self.cfg["perfis"][nome]
            if self.cfg["perfil"] == nome:
                self.cfg["perfil"] = next(iter(self.cfg["perfis"]))
            if self._ignorar_auto == nome:
                self._ignorar_auto = None
            salvar_config(self.cfg)
            self.trocar_perfil(self.cfg["perfil"])

        def vincular_jogo(self, exe, confirmar=True, parent=None, caminho=None):
            """Vincula um programa (.exe) ao perfil atual; `caminho` diz como abri-lo.
            Devolve True se algo mudou."""
            exe = str(exe).strip().strip('"').replace("\\", "/").split("/")[-1].lower()
            if not exe:
                return False
            if "." not in exe:
                exe += ".exe"
            atual = self.perfil_atual
            pf = self.cfg["perfis"][atual]
            dono = next((n for n, q in self.cfg["perfis"].items() if exe in q["jogos"]), None)
            if dono == atual:
                if caminho and pf["abrir"].get(exe) != caminho:
                    pf["abrir"][exe] = caminho
                    salvar_config(self.cfg)
                    return True
                return False
            if dono and confirmar and not messagebox.askyesno(
                    "Jogo já vinculado", "“%s” já ativa o perfil “%s”.\nMover para “%s”?" % (exe, dono, atual),
                    parent=parent or self):
                return False
            herdado = None
            if dono:
                self.cfg["perfis"][dono]["jogos"].remove(exe)
                herdado = self.cfg["perfis"][dono]["abrir"].pop(exe, None)
            pf["jogos"].append(exe)
            if caminho or herdado:
                pf["abrir"][exe] = caminho or herdado
            salvar_config(self.cfg)
            self.var_perfil_msg.set(self._texto_status_perfil())
            return True

        def definir_caminho(self, exe, caminho):
            """Define (ou limpa, se vazio) o que abre o jogo: caminho do .exe ou link."""
            pf = self.cfg["perfis"][self.perfil_atual]
            caminho = (caminho or "").strip().strip('"')
            if caminho:
                pf["abrir"][exe] = caminho
            else:
                pf["abrir"].pop(exe, None)
            salvar_config(self.cfg)

        def desvincular_jogo(self, exe):
            pf = self.cfg["perfis"][self.perfil_atual]
            if exe in pf["jogos"]:
                pf["jogos"].remove(exe)
                pf["abrir"].pop(exe, None)
                salvar_config(self.cfg)
                self.var_perfil_msg.set(self._texto_status_perfil())

        # ---- abrir o jogo
        def _pedir_caminho(self, exe, pai=None):
            """Pergunta onde está o jogo (seletor de arquivos) e guarda. Devolve o caminho ou None."""
            caminho = filedialog.askopenfilename(
                parent=pai or self, title="Onde está o jogo “%s”?" % exe, initialfile=exe,
                filetypes=[("Programas", "*.exe"), ("Todos", "*.*")])
            if caminho:
                self.definir_caminho(exe, caminho)
            return caminho or None

        def abrir_ou_pedir(self, exe, pai=None):
            """Abre o jogo; se ainda não sabe onde ele está, pergunta e abre em seguida."""
            destino = self.cfg["perfis"][self.perfil_atual]["abrir"].get(exe)
            if not destino:
                destino = caminho_do_programa(exe) or self._pedir_caminho(exe, pai)
                if not destino:
                    return False
                self.definir_caminho(exe, destino)
            self._abrir(exe, destino)
            return True

        def _abrir(self, exe, destino):
            ok, erro = abrir_jogo(destino)
            if ok:
                self.title("Emulador de Controles — abrindo %s…" % exe)
                self.after(4000, self._atualizar_perfis_ui)
            else:
                messagebox.showerror("Abrir jogo", erro, parent=self)

        def abrir_jogo_do_perfil(self):
            pf = self.cfg["perfis"][self.perfil_atual]
            opcoes = [(exe, pf["abrir"][exe]) for exe in pf["jogos"] if pf["abrir"].get(exe)]
            if not opcoes and len(pf["jogos"]) == 1:        # um jogo só, sem caminho: pergunta e abre
                self.abrir_ou_pedir(pf["jogos"][0])
            elif not opcoes:
                messagebox.showinfo(
                    "Abrir jogo", "Este perfil ainda não tem um jogo para abrir.\n\nNa próxima janela, "
                    "vincule o jogo com “Procurar .exe…” (ou use “Definir link ou caminho…” para um link da Steam/Epic).",
                    parent=self)
                self.gerenciar_jogos()
            elif len(opcoes) == 1:
                self._abrir(*opcoes[0])
            else:
                menu = tk.Menu(self, tearoff=0)
                for exe, destino in opcoes:
                    menu.add_command(label="Abrir %s" % exe, command=lambda e=exe, d=destino: self._abrir(e, d))
                self._menu_jogos = menu
                menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())

        def _escolher_processo(self, pai, ao_escolher):
            ignorar = {"system", "registry", "smss.exe", "csrss.exe", "wininit.exe", "services.exe",
                       "lsass.exe", "svchost.exe", "winlogon.exe", "fontdrvhost.exe", "dwm.exe",
                       "explorer.exe", "conhost.exe", "taskhostw.exe", "runtimebroker.exe", "sihost.exe",
                       "searchhost.exe", "ctfmon.exe", "spoolsv.exe", "audiodg.exe", "dllhost.exe",
                       "wmiprvse.exe", "system idle process", "memory compression", "secure system",
                       "python.exe", "pythonw.exe", "controle_ps4.exe", "[system process]"}
            todos = sorted(n for n in listar_processos() if n not in ignorar)
            dlg = tk.Toplevel(pai)
            dlg.title("Programas abertos")
            dlg.transient(pai)
            ttk.Label(dlg, justify="left", text="Abra o jogo e escolha o programa dele na lista.\n"
                      "Digite para filtrar.").grid(row=0, column=0, padx=10, pady=(10, 4), sticky="w")
            filtro = tk.StringVar()
            ttk.Entry(dlg, textvariable=filtro, width=40).grid(row=1, column=0, padx=10, sticky="ew")
            lb = tk.Listbox(dlg, height=14, width=40, exportselection=False)
            lb.grid(row=2, column=0, padx=10, pady=6)

            def encher(*_):
                lb.delete(0, "end")
                for n in todos:
                    if filtro.get().strip().lower() in n:
                        lb.insert("end", n)
            filtro.trace_add("write", encher)
            encher()

            def ok(_ev=None):
                sel = lb.curselection()
                if sel:
                    ao_escolher(lb.get(sel[0]))
                    dlg.destroy()
            lb.bind("<Double-Button-1>", ok)
            ttk.Button(dlg, text="Usar este programa", command=ok).grid(row=3, column=0, pady=(0, 10))
            return dlg

        def gerenciar_jogos(self):
            nome = self.perfil_atual
            dlg = tk.Toplevel(self)
            dlg.title("Jogos do perfil “%s”" % nome)
            dlg.transient(self)
            dlg.resizable(False, False)
            ttk.Label(dlg, justify="left", wraplength=470,
                      text="Quando um destes programas estiver aberto, o perfil “%s” é ativado sozinho "
                           "e o programa volta ao perfil anterior quando o jogo fechar. Os marcados com ▶ "
                           "também podem ser abertos pelo botão “▶ Jogar”." % nome
                      ).grid(row=0, column=0, columnspan=2, padx=10, pady=(10, 6), sticky="w")
            lb = tk.Listbox(dlg, height=8, width=36, exportselection=False)
            lb.grid(row=1, column=0, rowspan=6, padx=(10, 6), pady=4)
            destino = tk.StringVar()
            tk.Label(dlg, textvariable=destino, fg="#5f6368", wraplength=470, justify="left", height=2,
                     anchor="nw").grid(row=7, column=0, columnspan=2, padx=10, sticky="w")

            def jogos():
                return self.cfg["perfis"][nome]["jogos"]

            def recarregar():
                lb.delete(0, "end")
                for j in jogos():
                    lb.insert("end", ("▶ " if self.cfg["perfis"][nome]["abrir"].get(j) else "    ") + j)
                mostrar()

            def selecionado():
                sel = lb.curselection()
                return jogos()[sel[0]] if sel else None

            def mostrar(_ev=None):
                j = selecionado()
                if j is None:
                    destino.set("")
                else:
                    d = self.cfg["perfis"][nome]["abrir"].get(j)
                    destino.set("Abre: %s" % d if d else "Sem caminho para abrir. Use “Escolher o .exe para abrir…”.")
            lb.bind("<<ListboxSelect>>", mostrar)

            def adicionar(exe, caminho=None):
                if self.vincular_jogo(exe, parent=dlg, caminho=caminho):
                    recarregar()

            def procurar():
                caminho = filedialog.askopenfilename(parent=dlg, title="Escolha o .exe do jogo",
                                                     filetypes=[("Programas", "*.exe"), ("Todos", "*.*")])
                if caminho:
                    adicionar(caminho, caminho)

            def de_processo(exe):
                adicionar(exe, caminho_do_programa(exe))

            def escolher_exe():
                j = selecionado()
                if j and self._pedir_caminho(j, dlg):
                    recarregar()

            def definir():
                j = selecionado()
                if not j:
                    return
                atual = self.cfg["perfis"][nome]["abrir"].get(j, "")
                novo = simpledialog.askstring(
                    "Definir link ou caminho", "Caminho do .exe ou link para abrir “%s”\n"
                    "(ex.: C:\\Jogos\\jogo.exe  ou  steam://rungameid/1245620).\nDeixe vazio para remover." % j,
                    initialvalue=atual, parent=dlg)
                if novo is not None:
                    self.definir_caminho(j, novo)
                    recarregar()

            def abrir_sel():
                j = selecionado()
                if j:
                    self.abrir_ou_pedir(j, dlg)
                    recarregar()

            def remover():
                j = selecionado()
                if j:
                    self.desvincular_jogo(j)
                    recarregar()
            larg = 27
            for i, (txt, cmd) in enumerate((("Procurar .exe…", procurar),
                                            ("Escolher de um programa aberto…",
                                             lambda: self._escolher_processo(dlg, de_processo)),
                                            ("Escolher o .exe para abrir…", escolher_exe),
                                            ("Definir link ou caminho…", definir),
                                            ("▶ Abrir o selecionado", abrir_sel),
                                            ("Remover selecionado", remover)), start=1):
                ttk.Button(dlg, text=txt, width=larg, command=cmd).grid(row=i, column=1, padx=(0, 10), pady=2)
            manual = tk.StringVar()
            fr = ttk.Frame(dlg)
            fr.grid(row=8, column=0, columnspan=2, padx=10, pady=(4, 2), sticky="ew")
            ttk.Label(fr, text="Digitar o nome do .exe:").pack(side="left")
            ttk.Entry(fr, textvariable=manual, width=22).pack(side="left", padx=6)
            ttk.Button(fr, text="Adicionar", width=10,
                       command=lambda: (adicionar(manual.get()), manual.set(""))).pack(side="left")
            ttk.Button(dlg, text="Fechar", command=dlg.destroy).grid(row=9, column=0, columnspan=2, pady=10)
            recarregar()
            self._dlg_jogos = dlg
            return dlg

        def _mudou_auto(self):
            self.cfg["ativar_ao_abrir"] = bool(self.var_auto.get())
            salvar_config(self.cfg)

        def processar_fila(self):
            ultimo_visual = {}
            while True:
                try:
                    msg = self.fila.get_nowait()
                except queue.Empty:
                    break
                if msg[0] == "dispositivos":
                    self.dispositivos = msg[1]
                    for p in self.paineis.values():
                        p.atualizar_dispositivos(self.dispositivos)
                    continue
                painel = self.paineis.get(msg[1])
                if painel is None:
                    continue
                if msg[0] == "visual":
                    ultimo_visual[msg[1]] = msg[2]
                else:
                    painel.tratar(msg)
            for uid, est in ultimo_visual.items():
                if uid in self.paineis:
                    self.paineis[uid].atualizar_visual(est)
            self.after(40, self.processar_fila)

        def fechar(self):
            self.motor.parar = True
            self.motor.join(timeout=2)
            salvar_config(self.cfg)
            self.destroy()

    App().mainloop()


# ---------------------------------------------------------------- modos de texto
def modo_descobrir(cfg):
    pygame.init()
    pygame.joystick.init()
    indice = cfg["controles"][0]["joystick"]
    while pygame.joystick.get_count() <= indice:
        print("Aguardando o controle físico...")
        time.sleep(1)
        pygame.event.pump()
    joy = pygame.joystick.Joystick(indice)
    print("Controle:", joy.get_name())
    print("Mexa nos botões/analógicos. Ctrl+C para sair.\n")
    botoes = [0] * joy.get_numbuttons()
    eixos = [0.0] * joy.get_numaxes()
    hats = [(0, 0)] * joy.get_numhats()
    try:
        while True:
            pygame.event.pump()
            for i in range(joy.get_numbuttons()):
                v = joy.get_button(i)
                if v != botoes[i]:
                    botoes[i] = v
                    print("BOTÃO %d: %s" % (i, "pressionado" if v else "solto"))
            for i in range(joy.get_numaxes()):
                v = joy.get_axis(i)
                if abs(v - eixos[i]) > 0.25:
                    eixos[i] = v
                    print("EIXO  %d: %+.2f" % (i, v))
            for i in range(joy.get_numhats()):
                v = joy.get_hat(i)
                if v != hats[i]:
                    hats[i] = v
                    print("HAT   %d: %s" % (i, v))
            time.sleep(0.01)
    except KeyboardInterrupt:
        print("\nSaindo.")


def modo_console(cfg):
    motor = Motor(cfg, queue.Queue(maxsize=50))
    for sc in cfg["controles"]:
        motor.adicionar_slot(sc, True)
    motor.start()
    print("%d controle(s) virtual(is) ativo(s). Ctrl+C para encerrar." % len(cfg["controles"]))
    try:
        while motor.is_alive():
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    motor.parar = True
    motor.join(timeout=2)


def main():
    if "--config" in sys.argv:
        carregar_config()
        os.startfile(ARQUIVO_CONFIG)
    elif "--descobrir" in sys.argv:
        modo_descobrir(carregar_config())
    elif "--console" in sys.argv:
        modo_console(carregar_config())
    else:
        iniciar_gui(minimizado="--minimizado" in sys.argv)


if __name__ == "__main__":
    main()
