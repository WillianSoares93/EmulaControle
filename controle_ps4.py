"""
Controle genérico -> DualShock 4 virtual (Windows), com interface gráfica.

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
import os
import queue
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
CONFIG_PADRAO = {
    "indice_joystick": 0,
    "frequencia_hz": 250,
    "zona_morta": 0.08,
    "ativar_ao_abrir": True,
    # índice do botão físico -> nome do botão do DS4
    "botoes": {
        "0": "CROSS", "1": "CIRCLE", "2": "SQUARE", "3": "TRIANGLE",
        "4": "L1", "5": "R1", "6": "L2", "7": "R2",
        "8": "SHARE", "9": "OPTIONS", "10": "L3", "11": "R3", "12": "PS",
    },
    # índice do eixo físico (null = não usar)
    "eixos": {"lx": 0, "ly": 1, "rx": 2, "ry": 3, "l2": None, "r2": None},
    "inverter": {"lx": False, "ly": False, "rx": False, "ry": False},
    # "-1a1": gatilho repousa em -1 (padrão SDL) | "0a1": repousa em 0
    "faixa_gatilhos": "-1a1",
    # índice do hat (D-pad). null = D-pad vem como botões (veja "dpad_botoes")
    "dpad_hat": 0,
    "dpad_botoes": {"cima": None, "baixo": None, "esquerda": None, "direita": None},
}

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

D = vg.DS4_DPAD_DIRECTIONS
DPAD = {
    (0, 1): D.DS4_BUTTON_DPAD_NORTH,
    (1, 1): D.DS4_BUTTON_DPAD_NORTHEAST,
    (1, 0): D.DS4_BUTTON_DPAD_EAST,
    (1, -1): D.DS4_BUTTON_DPAD_SOUTHEAST,
    (0, -1): D.DS4_BUTTON_DPAD_SOUTH,
    (-1, -1): D.DS4_BUTTON_DPAD_SOUTHWEST,
    (-1, 0): D.DS4_BUTTON_DPAD_WEST,
    (-1, 1): D.DS4_BUTTON_DPAD_NORTHWEST,
    (0, 0): D.DS4_BUTTON_DPAD_NONE,
}


def completar(cfg, padrao):
    """Preenche chaves que faltarem (sem recriar mapeamentos de 'botoes' removidos)."""
    for k, v in padrao.items():
        if k not in cfg:
            cfg[k] = json.loads(json.dumps(v))
        elif isinstance(v, dict) and isinstance(cfg[k], dict) and k != "botoes":
            completar(cfg[k], v)
    return cfg


def carregar_config():
    if not os.path.exists(ARQUIVO_CONFIG):
        cfg = json.loads(json.dumps(CONFIG_PADRAO))
        salvar_config(cfg)
        return cfg
    try:
        with open(ARQUIVO_CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    return completar(cfg, CONFIG_PADRAO)


def salvar_config(cfg):
    try:
        with open(ARQUIVO_CONFIG, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    except OSError:
        pass


# ---------------------------------------------------------------- tradução do estado
def zona_morta(valor, limite):
    if abs(valor) < limite:
        return 0.0
    sinal = 1.0 if valor > 0 else -1.0
    return sinal * (abs(valor) - limite) / (1.0 - limite)


def ler_eixo(joy, indice, inverter=False):
    if indice is None or indice >= joy.get_numaxes():
        return 0.0
    v = joy.get_axis(indice)
    return -v if inverter else v


def valor_gatilho(joy, indice, cfg):
    """Valor 0..1 de um gatilho analógico, ou None se não houver eixo mapeado."""
    if indice is None or indice >= joy.get_numaxes():
        return None
    v = joy.get_axis(indice)
    if cfg["faixa_gatilhos"] != "0a1":
        v = (v + 1.0) / 2.0
    return max(0.0, min(1.0, v))


def ler_dpad(joy, cfg):
    """Direção do D-pad como (x, y), vindo do hat ou de 4 botões."""
    if cfg["dpad_hat"] is not None and cfg["dpad_hat"] < joy.get_numhats():
        return joy.get_hat(cfg["dpad_hat"])
    db, nb = cfg["dpad_botoes"], joy.get_numbuttons()

    def p(chave):
        i = db.get(chave)
        return i is not None and i < nb and bool(joy.get_button(i))
    return int(p("direita")) - int(p("esquerda")), int(p("cima")) - int(p("baixo"))


def estado_visual(joy, cfg):
    """Estado simplificado (para desenhar na interface)."""
    botoes = {int(k): v.upper() for k, v in cfg["botoes"].items()}
    nb = joy.get_numbuttons()
    ativos = {nome for i, nome in botoes.items() if i < nb and joy.get_button(i)}
    eixos, inv, zm = cfg["eixos"], cfg["inverter"], cfg["zona_morta"]
    est = {"botoes": ativos, "dpad": ler_dpad(joy, cfg)}
    for k in ("lx", "ly", "rx", "ry"):
        est[k] = zona_morta(ler_eixo(joy, eixos[k], inv[k]), zm)
    for k in ("l2", "r2"):
        v = valor_gatilho(joy, eixos.get(k), cfg)
        est[k] = v if v is not None else (1.0 if k.upper() in ativos else 0.0)
    return est


def aplicar(joy, virtual, cfg):
    """Copia o estado do controle físico para o DualShock 4 virtual."""
    botoes = {int(k): v.upper() for k, v in cfg["botoes"].items()}
    eixos, inv, zm = cfg["eixos"], cfg["inverter"], cfg["zona_morta"]
    nb = joy.get_numbuttons()

    for idx, nome in botoes.items():
        if idx >= nb or nome in ("L2", "R2"):
            continue
        apertado = joy.get_button(idx)
        if nome in BOTOES_DS4:
            (virtual.press_button if apertado else virtual.release_button)(BOTOES_DS4[nome])
        elif nome in ESPECIAIS_DS4:
            (virtual.press_special_button if apertado else virtual.release_special_button)(
                ESPECIAIS_DS4[nome])

    virtual.left_joystick_float(
        zona_morta(ler_eixo(joy, eixos["lx"], inv["lx"]), zm),
        zona_morta(ler_eixo(joy, eixos["ly"], inv["ly"]), zm))
    virtual.right_joystick_float(
        zona_morta(ler_eixo(joy, eixos["rx"], inv["rx"]), zm),
        zona_morta(ler_eixo(joy, eixos["ry"], inv["ry"]), zm))

    # gatilhos: usa o eixo analógico se existir, senão o botão
    for chave, nome, definir in (("l2", "L2", virtual.left_trigger_float),
                                 ("r2", "R2", virtual.right_trigger_float)):
        v = valor_gatilho(joy, eixos.get(chave), cfg)
        if v is None:
            idx = next((k for k, n in botoes.items() if n == nome), None)
            v = 1.0 if (idx is not None and idx < nb and joy.get_button(idx)) else 0.0
        definir(v)
        (virtual.press_button if v > 0.5 else virtual.release_button)(BOTOES_DS4[nome])

    x, y = ler_dpad(joy, cfg)
    virtual.directional_pad(DPAD[(x, y)])
    virtual.update()


# ---------------------------------------------------------------- motor (thread)
class Motor(threading.Thread):
    """Lê o controle físico e alimenta o controle virtual, em segundo plano."""

    def __init__(self, cfg, fila):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.fila = fila
        self.ativo = False       # emulação ligada?
        self.parar = False
        self.joy = None
        self.virtual = None
        self.captura = None      # (tipo, chave) enquanto espera o usuário apertar algo
        self.base = None
        self._ultima_busca = 0.0
        self._ultimo_vivo = 0.0
        self._ultimo_visual = 0.0
        self.excluir = set()

    def emitir(self, *msg):
        try:
            self.fila.put_nowait(msg)
        except queue.Full:
            pass

    # --- controle físico
    def abrir_joystick(self):
        agora = time.time()
        if agora - self._ultima_busca < 1.0:
            return
        self._ultima_busca = agora
        pygame.joystick.quit()
        pygame.joystick.init()
        idx = self.cfg["indice_joystick"]
        if pygame.joystick.get_count() > idx:
            self.joy = pygame.joystick.Joystick(idx)
            self.emitir("status", "%s  (%d botões, %d eixos, %d hats)" % (
                self.joy.get_name(), self.joy.get_numbuttons(),
                self.joy.get_numaxes(), self.joy.get_numhats()))
        else:
            self.emitir("status", None)

    # --- controle virtual
    def ligar_virtual(self):
        try:
            self.virtual = vg.VDS4Gamepad()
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
    def iniciar_captura(self, tipo, chave, excluir=()):
        self.excluir = set(excluir)
        joy = self.joy
        if joy is None:
            return False
        self.base = {
            "botoes": [bool(joy.get_button(i)) for i in range(joy.get_numbuttons())],
            "eixos": [joy.get_axis(i) for i in range(joy.get_numaxes())],
        }
        self.captura = (tipo, chave)
        return True

    def cancelar_captura(self):
        self.captura = None

    def verificar_captura(self, joy):
        tipo, chave = self.captura
        achado = None
        if tipo in ("botao", "dpad_botao"):
            atual = [bool(joy.get_button(i)) for i in range(joy.get_numbuttons())]
            for i, v in enumerate(atual):
                if v and i < len(self.base["botoes"]) and not self.base["botoes"][i]:
                    achado = i
                    break
            self.base["botoes"] = atual
        elif tipo == "eixo":
            for i in range(joy.get_numaxes()):
                if i in self.excluir:
                    continue
                if i < len(self.base["eixos"]) and abs(joy.get_axis(i) - self.base["eixos"][i]) > 0.6:
                    achado = i
                    break
        elif tipo == "hat":
            for i in range(joy.get_numhats()):
                if joy.get_hat(i) != (0, 0):
                    achado = i
                    break
        if achado is not None:
            self.captura = None
            self.emitir("capturado", tipo, chave, achado)

    # --- teste ao vivo
    def ao_vivo(self, joy):
        agora = time.time()
        if agora - self._ultimo_visual >= 0.04:
            self._ultimo_visual = agora
            self.emitir("visual", estado_visual(joy, self.cfg))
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

    # --- laço principal
    def ciclo(self):
        for ev in pygame.event.get():
            if ev.type == pygame.JOYDEVICEREMOVED:
                self.joy = None
                self.emitir("status", None)
        if not self.ativo:
            self.desligar_virtual()
        if self.joy is None:
            if self.virtual is not None:   # controle físico saiu: solta tudo
                self.virtual.reset()
                self.virtual.update()
            self.abrir_joystick()
            time.sleep(0.05)
            return
        joy = self.joy
        if self.captura:
            self.verificar_captura(joy)
        if self.ativo:
            if self.virtual is None:
                self.ligar_virtual()
            if self.virtual is not None:
                aplicar(joy, self.virtual, self.cfg)
        self.ao_vivo(joy)

    def run(self):
        pygame.init()
        pygame.joystick.init()
        try:
            while not self.parar:
                inicio = time.perf_counter()
                try:
                    self.ciclo()
                except Exception as e:
                    self.joy = None
                    self.emitir("status", None)
                    self.emitir("aviso", "Erro lendo o controle: %s" % e)
                    time.sleep(0.5)
                restante = 1.0 / max(1, self.cfg["frequencia_hz"]) - (time.perf_counter() - inicio)
                if restante > 0:
                    time.sleep(restante)
        finally:
            self.desligar_virtual()


# ---------------------------------------------------------------- interface gráfica
BG, CORPO, BORDA, BASE = "#16181d", "#2a2d34", "#4a505c", "#3b3f48"
DESTAQUE, HOVER, TXT, OKC, VAZIO = "#4fc3f7", "#ffd54f", "#c9cdd6", "#9ecbff", "#7a7f8a"

BOTOES_SIMPLES = {
    "CROSS": "X (Cross)", "CIRCLE": "Bola (Circle)", "SQUARE": "Quadrado (Square)",
    "TRIANGLE": "Triângulo (Triangle)", "L1": "L1", "R1": "R1", "SHARE": "Share",
    "OPTIONS": "Options", "PS": "Botão PS", "TOUCHPAD": "Touchpad (clique)",
}
PARTE_DO_EIXO = {"lx": "LSTICK", "ly": "LSTICK", "rx": "RSTICK", "ry": "RSTICK",
                 "l2": "L2", "r2": "R2"}


def iniciar_gui(minimizado=False):
    import tkinter as tk
    from tkinter import messagebox, ttk

    def misturar(c1, c2, t):
        t = max(0.0, min(1.0, t))
        a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
        b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
        return "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))

    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title("Controle PS4 Virtual")
            self.resizable(False, False)
            self.cfg = carregar_config()
            self.fila = queue.Queue(maxsize=500)
            self.motor = Motor(self.cfg, self.fila)
            self.motor.ativo = bool(self.cfg.get("ativar_ao_abrir", True))
            self.emulando = False
            self.timer_captura = None
            self.sequencia = []
            self.excluir = set()
            self.parte_ativa = None
            self.partes = {}
            self.sticks = {}
            self.dpad_rects = {}
            self._vars_menu = []
            self._montar()
            self._desenhar()
            self.atualizar_rotulos()
            self.atualizar_emu()
            self.motor.start()
            self.protocol("WM_DELETE_WINDOW", self.fechar)
            self.after(40, self.processar_fila)
            if minimizado:
                self.iconify()

        # ------------------------------------------------ layout geral
        def _montar(self):
            pad = {"padx": 8, "pady": 4}
            topo = ttk.Frame(self)
            topo.grid(row=0, column=0, sticky="ew", **pad)
            ttk.Label(topo, text="Controle físico:").grid(row=0, column=0, sticky="w")
            self.var_ctrl = tk.StringVar(value="Procurando controle... (conecte o USB)")
            ttk.Label(topo, textvariable=self.var_ctrl).grid(row=0, column=1, sticky="w", padx=6)
            self.var_emu = tk.StringVar()
            self.lbl_emu = tk.Label(topo, textvariable=self.var_emu, font=("Segoe UI", 10, "bold"))
            self.lbl_emu.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
            self.btn_emu = ttk.Button(topo, command=self.alternar, width=34)
            self.btn_emu.grid(row=2, column=0, columnspan=2, sticky="w", pady=4)
            self.var_msg = tk.StringVar(
                value="Clique numa parte do controle desenhado para mapear. "
                      "Botão direito: mais opções.")
            tk.Label(topo, textvariable=self.var_msg, wraplength=700, justify="left",
                     fg="#0b5394", font=("Segoe UI", 10)).grid(row=3, column=0, columnspan=2, sticky="w")

            self.cv = tk.Canvas(self, width=720, height=470, bg=BG, highlightthickness=0)
            self.cv.grid(row=1, column=0, **pad)

            baixo = ttk.Frame(self)
            baixo.grid(row=2, column=0, sticky="ew", **pad)
            fa = ttk.LabelFrame(baixo, text=" Ajustes ")
            fa.grid(row=0, column=0, sticky="nw")
            ttk.Label(fa, text="Zona morta dos analógicos:").grid(row=0, column=0, sticky="w", padx=4)
            self.var_zm = tk.StringVar(value="%.2f" % self.cfg["zona_morta"])
            esc = ttk.Scale(fa, from_=0.0, to=0.4, length=130, command=self._mudou_zm)
            esc.set(self.cfg["zona_morta"])
            esc.grid(row=0, column=1, padx=6)
            esc.bind("<ButtonRelease-1>", lambda e: salvar_config(self.cfg))
            ttk.Label(fa, textvariable=self.var_zm, width=5).grid(row=0, column=2)
            ttk.Label(fa, text="Faixa dos gatilhos (L2/R2):").grid(row=1, column=0, sticky="w", padx=4)
            self.var_faixa = tk.StringVar(value=self.cfg["faixa_gatilhos"])
            cb = ttk.Combobox(fa, textvariable=self.var_faixa, values=["-1a1", "0a1"],
                              width=6, state="readonly")
            cb.grid(row=1, column=1, sticky="w", padx=6)
            cb.bind("<<ComboboxSelected>>", self._mudou_faixa)
            self.var_auto = tk.BooleanVar(value=self.cfg.get("ativar_ao_abrir", True))
            ttk.Checkbutton(fa, text="Ativar o controle virtual ao abrir o programa",
                            variable=self.var_auto, command=self._mudou_auto
                            ).grid(row=2, column=0, columnspan=3, sticky="w", padx=4, pady=(4, 2))
            ttk.Button(fa, text="Restaurar padrão", command=self.restaurar
                       ).grid(row=3, column=0, sticky="w", padx=4, pady=(2, 4))

            fv = ttk.LabelFrame(baixo, text=" Teste ao vivo (índices enviados pelo controle físico) ")
            fv.grid(row=0, column=1, sticky="nw", padx=(10, 0))
            self.var_vivo = tk.StringVar(value="Botões: -\nEixos: -\nHat: -")
            ttk.Label(fv, textvariable=self.var_vivo, font=("Consolas", 10), width=48,
                      anchor="w", justify="left").grid(row=0, column=0, padx=6, pady=4)

        # ------------------------------------------------ desenho do DualShock 4
        def _registrar(self, nome, shapes, badge_xy):
            tag = "p:" + nome
            b = self.cv.create_text(badge_xy[0], badge_xy[1], text="", fill=VAZIO,
                                    font=("Segoe UI", 8), tags=(tag,))
            self.partes[nome] = {"shapes": shapes, "badge": b}
            self.cv.tag_bind(tag, "<Button-1>", lambda e, n=nome: self.clicou(n, e, False))
            self.cv.tag_bind(tag, "<Button-3>", lambda e, n=nome: self.clicou(n, e, True))
            self.cv.tag_bind(tag, "<Enter>", lambda e, n=nome: self.hover(n, True))
            self.cv.tag_bind(tag, "<Leave>", lambda e, n=nome: self.hover(n, False))

        def _ret(self, nome, x1, y1, x2, y2, texto, badge, fonte=("Segoe UI", 10, "bold")):
            tag = "p:" + nome
            s = self.cv.create_rectangle(x1, y1, x2, y2, fill=BASE, outline=BORDA, width=2, tags=(tag,))
            self.cv.create_text((x1 + x2) / 2, (y1 + y2) / 2, text=texto, fill=TXT,
                                font=fonte, tags=(tag,))
            self._registrar(nome, [s], badge)

        def _circ(self, nome, cx, cy, r, simbolo, cor, badge, fonte=("Segoe UI Symbol", 15, "bold")):
            tag = "p:" + nome
            s = self.cv.create_oval(cx - r, cy - r, cx + r, cy + r, fill=BASE, outline=BORDA,
                                    width=2, tags=(tag,))
            self.cv.create_text(cx, cy, text=simbolo, fill=cor, font=fonte, tags=(tag,))
            self._registrar(nome, [s], badge)

        def _desenhar(self):
            cv = self.cv
            corpo = [(135, 160), (215, 135), (505, 135), (585, 160), (640, 250), (680, 370),
                     (655, 430), (600, 430), (545, 365), (500, 335), (220, 335), (175, 365),
                     (120, 430), (65, 430), (40, 370), (80, 250)]
            cv.create_polygon(corpo, smooth=True, fill=CORPO, outline=BORDA, width=2)

            self._ret("L2", 145, 50, 235, 100, "L2", (112, 75))
            self._ret("R2", 485, 50, 575, 100, "R2", (608, 75))
            self._ret("L1", 125, 108, 245, 132, "L1", (95, 120))
            self._ret("R1", 475, 108, 595, 132, "R1", (625, 120))

            self._ret("TOUCHPAD", 268, 150, 452, 238, "TOUCHPAD", (360, 225), ("Segoe UI", 9))
            self._ret("SHARE", 230, 165, 252, 200, "", (241, 152))
            self._ret("OPTIONS", 468, 165, 490, 200, "", (479, 152))
            cv.create_text(241, 212, text="SHARE", fill=VAZIO, font=("Segoe UI", 7))
            cv.create_text(479, 212, text="OPTIONS", fill=VAZIO, font=("Segoe UI", 7))
            self._circ("PS", 360, 290, 15, "PS", TXT, (360, 318), ("Segoe UI", 9, "bold"))

            # D-pad
            tag = "p:DPAD"
            retas = {"cima": (153, 177, 177, 203), "baixo": (153, 227, 177, 253),
                     "esquerda": (127, 203, 153, 227), "direita": (177, 203, 203, 227),
                     "centro": (153, 203, 177, 227)}
            ids = []
            for k, (x1, y1, x2, y2) in retas.items():
                i = cv.create_rectangle(x1, y1, x2, y2, fill=BASE, outline=BORDA, width=2, tags=(tag,))
                ids.append(i)
                if k != "centro":
                    self.dpad_rects[k] = i
            self._registrar("DPAD", ids, (165, 270))

            # botões de ação
            self._circ("TRIANGLE", 555, 175, 19, "△", "#4cc9a0", (555, 148))
            self._circ("CIRCLE", 595, 215, 19, "○", "#ef6a7c", (634, 215))
            self._circ("CROSS", 555, 255, 19, "✕", "#6c9bff", (555, 287))
            self._circ("SQUARE", 515, 215, 19, "□", "#e59ad3", (476, 215))

            # analógicos
            for nome, cx, cy in (("LSTICK", 255, 290), ("RSTICK", 465, 290)):
                tag = "p:" + nome
                base = cv.create_oval(cx - 38, cy - 38, cx + 38, cy + 38, fill="#202329",
                                      outline=BORDA, width=2, tags=(tag,))
                dot = cv.create_oval(cx - 22, cy - 22, cx + 22, cy + 22, fill=BASE,
                                     outline=BORDA, width=2, tags=(tag,))
                self.sticks[nome] = (cx, cy, dot)
                self._registrar(nome, [base, dot], (cx, cy + 58))

            cv.create_text(360, 458, fill=VAZIO, font=("Segoe UI", 9),
                           text="Clique numa parte para mapear  ·  botão direito: opções  ·  "
                                "as partes acendem quando você aperta o controle físico")

        # ------------------------------------------------ destaque e rótulos
        def hover(self, nome, entrou):
            self.cv.config(cursor="hand2" if entrou else "")
            if nome == self.parte_ativa:
                return
            for s in self.partes[nome]["shapes"]:
                self.cv.itemconfig(s, outline=HOVER if entrou else BORDA)

        def marcar_ativa(self, nome):
            if self.parte_ativa:
                for s in self.partes[self.parte_ativa]["shapes"]:
                    self.cv.itemconfig(s, outline=BORDA, width=2)
            self.parte_ativa = nome
            if nome:
                for s in self.partes[nome]["shapes"]:
                    self.cv.itemconfig(s, outline=HOVER, width=4)

        def _idx_botao(self, nome):
            return ",".join(str(i) for i in sorted(
                int(k) for k, v in self.cfg["botoes"].items() if v == nome))

        def texto_parte(self, nome):
            c = self.cfg
            if nome in BOTOES_SIMPLES:
                return self._idx_botao(nome)
            if nome in ("L2", "R2"):
                p = []
                b = self._idx_botao(nome)
                e = c["eixos"].get(nome.lower())
                if b:
                    p.append("botão " + b)
                if e is not None:
                    p.append("eixo %d" % e)
                return " / ".join(p)
            if nome == "DPAD":
                if c["dpad_hat"] is not None:
                    return "hat %d" % c["dpad_hat"]
                if any(v is not None for v in c["dpad_botoes"].values()):
                    return "botões " + "/".join(str(c["dpad_botoes"][k]) if c["dpad_botoes"][k] is not None
                                                else "-" for k in ("cima", "baixo", "esquerda", "direita"))
                return ""
            p = "l" if nome == "LSTICK" else "r"
            h, v = c["eixos"].get(p + "x"), c["eixos"].get(p + "y")
            partes = []
            if h is not None or v is not None:
                partes.append("H:%s V:%s" % ("-" if h is None else h, "-" if v is None else v))
            b3 = self._idx_botao("L3" if p == "l" else "R3")
            if b3:
                partes.append(("L3:" if p == "l" else "R3:") + b3)
            return "  ".join(partes)

        def atualizar_rotulos(self):
            for nome, d in self.partes.items():
                t = self.texto_parte(nome)
                self.cv.itemconfig(d["badge"], text=t or "não mapeado", fill=OKC if t else VAZIO)

        def atualizar_visual(self, est):
            ativos = est["botoes"]
            for nome in BOTOES_SIMPLES:
                self.cv.itemconfig(self.partes[nome]["shapes"][0],
                                   fill=DESTAQUE if nome in ativos else BASE)
            self.cv.itemconfig(self.partes["L2"]["shapes"][0], fill=misturar(BASE, DESTAQUE, est["l2"]))
            self.cv.itemconfig(self.partes["R2"]["shapes"][0], fill=misturar(BASE, DESTAQUE, est["r2"]))
            x, y = est["dpad"]
            ligados = {"cima": y > 0, "baixo": y < 0, "esquerda": x < 0, "direita": x > 0}
            for k, i in self.dpad_rects.items():
                self.cv.itemconfig(i, fill=DESTAQUE if ligados[k] else BASE)
            for nome, (cx, cy, dot) in self.sticks.items():
                p = "l" if nome == "LSTICK" else "r"
                dx, dy = est[p + "x"] * 14, est[p + "y"] * 14
                self.cv.coords(dot, cx + dx - 22, cy + dy - 22, cx + dx + 22, cy + dy + 22)
                self.cv.itemconfig(dot, fill=DESTAQUE if ("L3" if p == "l" else "R3") in ativos else BASE)

        def atualizar_emu(self):
            if self.motor.ativo and self.emulando:
                self.var_emu.set("● ATIVO - o Windows enxerga um controle PS4 (DualShock 4)")
                self.lbl_emu.config(fg="#188038")
                self.btn_emu.config(text="Desativar controle PS4 virtual")
            elif self.motor.ativo:
                self.var_emu.set("◐ Ativando... (aguardando o controle físico)")
                self.lbl_emu.config(fg="#b06000")
                self.btn_emu.config(text="Desativar controle PS4 virtual")
            else:
                self.var_emu.set("○ DESLIGADO - nenhum controle PS4 virtual criado")
                self.lbl_emu.config(fg="#5f6368")
                self.btn_emu.config(text="Ativar controle PS4 virtual")

        # ------------------------------------------------ cliques e menus
        def popup(self, menu, ev):
            try:
                menu.tk_popup(ev.x_root, ev.y_root)
            finally:
                menu.grab_release()

        def clicou(self, nome, ev, direito):
            if self.parte_ativa and self.timer_captura is None:
                self.marcar_ativa(None)
            menu = tk.Menu(self, tearoff=0)
            if nome in BOTOES_SIMPLES:
                rot = BOTOES_SIMPLES[nome]
                seq = [("botao", nome, "Aperte no controle físico o botão que será: %s" % rot)]
                if not direito:
                    self.iniciar_sequencia(seq)
                    return
                menu.add_command(label="Mapear %s" % rot, command=lambda: self.iniciar_sequencia(seq))
                menu.add_command(label="Limpar", command=lambda: self.limpar("botao", nome))
            elif nome in ("L2", "R2"):
                chave = nome.lower()
                menu.add_command(label="Mapear como botão (aperte o gatilho)", command=lambda: self.iniciar_sequencia(
                    [("botao", nome, "Aperte o gatilho %s no controle físico" % nome)]))
                menu.add_command(label="Mapear como gatilho analógico (puxe até o fim)", command=lambda: self.iniciar_sequencia(
                    [("eixo", chave, "Puxe o gatilho %s até o fim" % nome)]))
                menu.add_separator()
                menu.add_command(label="Limpar botão", command=lambda: self.limpar("botao", nome))
                menu.add_command(label="Limpar eixo", command=lambda: self.limpar("eixo", chave))
            elif nome == "DPAD":
                menu.add_command(label="Mapear D-pad inteiro (hat)", command=lambda: self.iniciar_sequencia(
                    [("hat", "dpad", "Aperte uma direção do D-pad no controle físico")]))
                menu.add_command(label="Mapear as 4 direções como botões", command=lambda: self.iniciar_sequencia(
                    [("dpad_botao", k, "Aperte no controle físico: D-pad %s" % k.upper())
                     for k in ("cima", "baixo", "esquerda", "direita")]))
                menu.add_separator()
                menu.add_command(label="Limpar D-pad", command=self.limpar_dpad)
            else:  # analógicos
                p = "l" if nome == "LSTICK" else "r"
                lado = "ESQUERDO" if p == "l" else "DIREITO"
                menu.add_command(label="Mapear os eixos (horizontal e vertical)", command=lambda: self.iniciar_sequencia([
                    ("eixo", p + "x", "Analógico %s: mova só para os LADOS" % lado),
                    ("eixo", p + "y", "Analógico %s: mova só para CIMA e BAIXO" % lado)]))
                b3 = "L3" if p == "l" else "R3"
                menu.add_command(label="Mapear o clique (%s)" % b3, command=lambda: self.iniciar_sequencia(
                    [("botao", b3, "Aperte (clique) o analógico %s" % lado)]))
                menu.add_separator()
                for eixo, rot in ((p + "x", "Inverter horizontal"), (p + "y", "Inverter vertical")):
                    var = tk.BooleanVar(value=self.cfg["inverter"].get(eixo, False))
                    self._vars_menu.append(var)
                    menu.add_checkbutton(label=rot, variable=var,
                                         command=lambda e=eixo, v=var: self._set_inv(e, v.get()))
                menu.add_separator()
                menu.add_command(label="Limpar analógico", command=lambda: self.limpar_stick(p))
            self.popup(menu, ev)

        # ------------------------------------------------ captura
        def iniciar_sequencia(self, lista):
            self.cancelar_timer()
            self.sequencia = list(lista)
            self.excluir = set()
            self.proximo_passo()

        def proximo_passo(self):
            if not self.sequencia:
                self.excluir = set()
                return
            tipo, chave, instrucao = self.sequencia.pop(0)
            if not self.motor.iniciar_captura(tipo, chave, excluir=self.excluir):
                self.sequencia = []
                messagebox.showinfo("Controle PS4", "Conecte o controle físico primeiro.")
                return
            if tipo in ("botao",) and chave in ("L3", "R3"):
                parte = "LSTICK" if chave == "L3" else "RSTICK"
            elif tipo == "eixo":
                parte = PARTE_DO_EIXO[chave]
            elif tipo in ("hat", "dpad_botao"):
                parte = "DPAD"
            else:
                parte = chave
            self.marcar_ativa(parte)
            self.var_msg.set(instrucao + "   (10 s)")
            self.timer_captura = self.after(10000, self.timeout_captura)

        def cancelar_timer(self):
            if self.timer_captura:
                self.after_cancel(self.timer_captura)
                self.timer_captura = None

        def timeout_captura(self):
            self.timer_captura = None
            self.motor.cancelar_captura()
            self.sequencia = []
            self.excluir = set()
            self.marcar_ativa(None)
            self.var_msg.set("Tempo esgotado. Clique de novo na parte do controle para mapear.")

        def aplicar_captura(self, tipo, chave, idx):
            self.cancelar_timer()
            aviso = ""
            if tipo == "botao":
                anterior = self.cfg["botoes"].get(str(idx))
                if anterior and anterior != chave:
                    aviso = " (esse botão era %s)" % anterior
                for k in [k for k, v in self.cfg["botoes"].items() if v == chave]:
                    del self.cfg["botoes"][k]
                self.cfg["botoes"][str(idx)] = chave
            elif tipo == "eixo":
                self.cfg["eixos"][chave] = idx
                self.excluir.add(idx)
            elif tipo == "hat":
                self.cfg["dpad_hat"] = idx
            elif tipo == "dpad_botao":
                self.cfg["dpad_botoes"][chave] = idx
                self.cfg["dpad_hat"] = None   # D-pad por botões substitui o hat
            salvar_config(self.cfg)
            self.atualizar_rotulos()
            self.marcar_ativa(None)
            self.var_msg.set("Mapeado! (índice %d)%s. Salvo automaticamente." % (idx, aviso))
            if self.sequencia:
                self.after(450, self.proximo_passo)
            else:
                self.excluir = set()

        # ------------------------------------------------ limpar / ajustes
        def limpar(self, tipo, chave):
            if tipo == "botao":
                for k in [k for k, v in self.cfg["botoes"].items() if v == chave]:
                    del self.cfg["botoes"][k]
            elif tipo == "eixo":
                self.cfg["eixos"][chave] = None
            salvar_config(self.cfg)
            self.atualizar_rotulos()

        def limpar_dpad(self):
            self.cfg["dpad_hat"] = None
            for k in self.cfg["dpad_botoes"]:
                self.cfg["dpad_botoes"][k] = None
            salvar_config(self.cfg)
            self.atualizar_rotulos()

        def limpar_stick(self, p):
            self.cfg["eixos"][p + "x"] = None
            self.cfg["eixos"][p + "y"] = None
            self.limpar("botao", "L3" if p == "l" else "R3")

        def alternar(self):
            self.motor.ativo = not self.motor.ativo
            self.atualizar_emu()

        def restaurar(self):
            if messagebox.askyesno("Restaurar padrão", "Voltar todos os mapeamentos ao padrão?"):
                self.cfg.clear()
                self.cfg.update(json.loads(json.dumps(CONFIG_PADRAO)))
                salvar_config(self.cfg)
                self.atualizar_rotulos()
                self.var_faixa.set(self.cfg["faixa_gatilhos"])
                self.var_msg.set("Configuração restaurada.")

        def _set_inv(self, eixo, valor):
            self.cfg["inverter"][eixo] = bool(valor)
            salvar_config(self.cfg)

        def _mudou_zm(self, valor):
            self.cfg["zona_morta"] = round(float(valor), 2)
            self.var_zm.set("%.2f" % self.cfg["zona_morta"])

        def _mudou_faixa(self, _=None):
            self.cfg["faixa_gatilhos"] = self.var_faixa.get()
            salvar_config(self.cfg)

        def _mudou_auto(self):
            self.cfg["ativar_ao_abrir"] = bool(self.var_auto.get())
            salvar_config(self.cfg)

        # ------------------------------------------------ mensagens da thread
        def processar_fila(self):
            ultimo_visual = None
            while True:
                try:
                    msg = self.fila.get_nowait()
                except queue.Empty:
                    break
                tipo = msg[0]
                if tipo == "visual":
                    ultimo_visual = msg[1]
                elif tipo == "status":
                    self.var_ctrl.set(msg[1] or "Nenhum controle encontrado (conecte o USB)")
                elif tipo == "ao_vivo":
                    self.var_vivo.set(msg[1])
                elif tipo == "capturado":
                    self.aplicar_captura(msg[1], msg[2], msg[3])
                elif tipo == "emulacao":
                    self.emulando = bool(msg[1])
                    self.atualizar_emu()
                elif tipo == "aviso":
                    self.var_msg.set(msg[1])
                elif tipo == "erro":
                    self.atualizar_emu()
                    messagebox.showerror("Controle PS4", msg[1])
            if ultimo_visual is not None:
                self.atualizar_visual(ultimo_visual)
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
    while pygame.joystick.get_count() <= cfg["indice_joystick"]:
        print("Aguardando o controle físico...")
        time.sleep(1)
        pygame.joystick.quit()
        pygame.joystick.init()
    joy = pygame.joystick.Joystick(cfg["indice_joystick"])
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
    motor = Motor(cfg, queue.Queue(maxsize=10))
    motor.ativo = True
    motor.start()
    print("Controle DualShock 4 virtual ativo. Ctrl+C para encerrar.")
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
