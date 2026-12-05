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

    # D-pad
    if cfg["dpad_hat"] is not None and cfg["dpad_hat"] < joy.get_numhats():
        x, y = joy.get_hat(cfg["dpad_hat"])
    else:
        db = cfg["dpad_botoes"]

        def p(chave):
            i = db.get(chave)
            return i is not None and i < nb and bool(joy.get_button(i))
        x = int(p("direita")) - int(p("esquerda"))
        y = int(p("cima")) - int(p("baixo"))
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
    def iniciar_captura(self, tipo, chave):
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
ROTULOS_BOTOES = [
    ("CROSS", "X (Cross)"), ("CIRCLE", "Bola (Circle)"),
    ("SQUARE", "Quadrado (Square)"), ("TRIANGLE", "Triângulo (Triangle)"),
    ("L1", "L1"), ("R1", "R1"), ("L2", "L2 (se for botão)"), ("R2", "R2 (se for botão)"),
    ("SHARE", "Share"), ("OPTIONS", "Options"),
    ("L3", "L3 (clique no analógico esq.)"), ("R3", "R3 (clique no analógico dir.)"),
    ("PS", "Botão PS"),
]
ROTULOS_EIXOS = [
    ("lx", "Analógico esquerdo - horizontal"), ("ly", "Analógico esquerdo - vertical"),
    ("rx", "Analógico direito - horizontal"), ("ry", "Analógico direito - vertical"),
    ("l2", "L2 (gatilho analógico)"), ("r2", "R2 (gatilho analógico)"),
]
ROTULOS_DPAD = [("cima", "D-pad Cima"), ("baixo", "D-pad Baixo"),
                ("esquerda", "D-pad Esquerda"), ("direita", "D-pad Direita")]


def iniciar_gui(minimizado=False):
    import tkinter as tk
    from tkinter import messagebox, ttk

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
            self.lbl = {}
            self.var_inv = {}
            self._montar()
            self.atualizar_rotulos()
            self.atualizar_emu()
            self.motor.start()
            self.protocol("WM_DELETE_WINDOW", self.fechar)
            self.after(50, self.processar_fila)
            if minimizado:
                self.iconify()

        # ------------------------------------------------ montagem
        def _montar(self):
            pad = {"padx": 8, "pady": 4}
            topo = ttk.Frame(self)
            topo.grid(row=0, column=0, columnspan=2, sticky="ew", **pad)
            ttk.Label(topo, text="Controle físico:").grid(row=0, column=0, sticky="w")
            self.var_ctrl = tk.StringVar(value="Procurando controle... (conecte o USB)")
            ttk.Label(topo, textvariable=self.var_ctrl).grid(row=0, column=1, sticky="w", padx=6)
            self.var_emu = tk.StringVar()
            self.lbl_emu = tk.Label(topo, textvariable=self.var_emu, font=("Segoe UI", 10, "bold"))
            self.lbl_emu.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
            self.btn_emu = ttk.Button(topo, command=self.alternar, width=34)
            self.btn_emu.grid(row=2, column=0, columnspan=2, sticky="w", pady=4)
            self.var_msg = tk.StringVar(
                value="Para mapear: clique em Mapear e depois aperte/mova o controle físico.")
            ttk.Label(topo, textvariable=self.var_msg, wraplength=700,
                      foreground="#0b5394").grid(row=3, column=0, columnspan=2, sticky="w")

            # botões
            fb = ttk.LabelFrame(self, text=" Botões ")
            fb.grid(row=1, column=0, sticky="nsew", **pad)
            for i, (nome, rot) in enumerate(ROTULOS_BOTOES):
                self._linha(fb, i, "botao", nome, rot)

            # direita
            dir_ = ttk.Frame(self)
            dir_.grid(row=1, column=1, sticky="nsew")
            fe = ttk.LabelFrame(dir_, text=" Analógicos e gatilhos ")
            fe.grid(row=0, column=0, sticky="ew", **pad)
            for i, (chave, rot) in enumerate(ROTULOS_EIXOS):
                self._linha(fe, i, "eixo", chave, rot, inverter=chave in self.cfg["inverter"])

            fd = ttk.LabelFrame(dir_, text=" D-pad (setas) ")
            fd.grid(row=1, column=0, sticky="ew", **pad)
            self._linha(fd, 0, "hat", "dpad", "D-pad inteiro (hat)")
            for i, (chave, rot) in enumerate(ROTULOS_DPAD):
                self._linha(fd, i + 1, "dpad_botao", chave, rot + " (se for botão)")

            fa = ttk.LabelFrame(dir_, text=" Ajustes ")
            fa.grid(row=2, column=0, sticky="ew", **pad)
            ttk.Label(fa, text="Zona morta dos analógicos:").grid(row=0, column=0, sticky="w")
            self.var_zm = tk.StringVar(value="%.2f" % self.cfg["zona_morta"])
            esc = ttk.Scale(fa, from_=0.0, to=0.4, length=140, command=self._mudou_zm)
            esc.set(self.cfg["zona_morta"])
            esc.grid(row=0, column=1, padx=6)
            esc.bind("<ButtonRelease-1>", lambda e: salvar_config(self.cfg))
            ttk.Label(fa, textvariable=self.var_zm, width=5).grid(row=0, column=2)
            ttk.Label(fa, text="Faixa dos gatilhos (L2/R2):").grid(row=1, column=0, sticky="w")
            self.var_faixa = tk.StringVar(value=self.cfg["faixa_gatilhos"])
            cb = ttk.Combobox(fa, textvariable=self.var_faixa, values=["-1a1", "0a1"],
                              width=6, state="readonly")
            cb.grid(row=1, column=1, sticky="w", padx=6)
            cb.bind("<<ComboboxSelected>>", self._mudou_faixa)
            self.var_auto = tk.BooleanVar(value=self.cfg.get("ativar_ao_abrir", True))
            ttk.Checkbutton(fa, text="Ativar o controle virtual ao abrir o programa",
                            variable=self.var_auto, command=self._mudou_auto
                            ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))

            # teste ao vivo
            fv = ttk.LabelFrame(self, text=" Teste ao vivo (o que o controle físico está enviando) ")
            fv.grid(row=2, column=0, columnspan=2, sticky="ew", **pad)
            self.var_vivo = tk.StringVar(value="Botões: -\nEixos: -\nHat: -")
            ttk.Label(fv, textvariable=self.var_vivo, font=("Consolas", 10),
                      width=90, anchor="w", justify="left").grid(row=0, column=0, padx=6, pady=4)
            ttk.Button(self, text="Restaurar padrão", command=self.restaurar
                       ).grid(row=3, column=0, sticky="w", **pad)

        def _linha(self, pai, linha, tipo, chave, rotulo, inverter=False):
            ttk.Label(pai, text=rotulo, width=30, anchor="w").grid(row=linha, column=0, sticky="w", pady=1, padx=4)
            lbl = ttk.Label(pai, text="-", width=6, anchor="center", relief="groove")
            lbl.grid(row=linha, column=1, padx=4)
            self.lbl[(tipo, chave)] = lbl
            ttk.Button(pai, text="Mapear", width=8,
                       command=lambda: self.mapear(tipo, chave, rotulo)).grid(row=linha, column=2)
            ttk.Button(pai, text="Limpar", width=7,
                       command=lambda: self.limpar(tipo, chave)).grid(row=linha, column=3, padx=(2, 4))
            if inverter:
                v = tk.BooleanVar(value=self.cfg["inverter"].get(chave, False))
                self.var_inv[chave] = v
                ttk.Checkbutton(pai, text="Inverter", variable=v,
                                command=lambda: self._mudou_inv(chave)).grid(row=linha, column=4, padx=(0, 4))

        # ------------------------------------------------ rótulos
        def atualizar_rotulos(self):
            for nome, _ in ROTULOS_BOTOES:
                idx = sorted(int(k) for k, v in self.cfg["botoes"].items() if v == nome)
                self.lbl[("botao", nome)].config(text=", ".join(map(str, idx)) or "-")
            for chave, _ in ROTULOS_EIXOS:
                v = self.cfg["eixos"].get(chave)
                self.lbl[("eixo", chave)].config(text="-" if v is None else str(v))
            h = self.cfg["dpad_hat"]
            self.lbl[("hat", "dpad")].config(text="-" if h is None else str(h))
            for chave, _ in ROTULOS_DPAD:
                v = self.cfg["dpad_botoes"].get(chave)
                self.lbl[("dpad_botao", chave)].config(text="-" if v is None else str(v))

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

        # ------------------------------------------------ ações
        def alternar(self):
            self.motor.ativo = not self.motor.ativo
            self.atualizar_emu()

        def mapear(self, tipo, chave, rotulo):
            self.cancelar_timer()
            if not self.motor.iniciar_captura(tipo, chave):
                messagebox.showinfo("Controle PS4", "Conecte o controle físico primeiro.")
                return
            acao = "mova o D-pad" if tipo == "hat" else (
                "mova o eixo/gatilho" if tipo == "eixo" else "aperte o botão")
            self.var_msg.set("Agora %s no controle físico para: %s  (10 s)" % (acao, rotulo))
            self.timer_captura = self.after(10000, self.timeout_captura)

        def cancelar_timer(self):
            if self.timer_captura:
                self.after_cancel(self.timer_captura)
                self.timer_captura = None

        def timeout_captura(self):
            self.timer_captura = None
            self.motor.cancelar_captura()
            self.var_msg.set("Tempo esgotado. Clique em Mapear para tentar de novo.")

        def limpar(self, tipo, chave):
            if tipo == "botao":
                for k in [k for k, v in self.cfg["botoes"].items() if v == chave]:
                    del self.cfg["botoes"][k]
            elif tipo == "eixo":
                self.cfg["eixos"][chave] = None
            elif tipo == "dpad_botao":
                self.cfg["dpad_botoes"][chave] = None
            elif tipo == "hat":
                self.cfg["dpad_hat"] = None
            salvar_config(self.cfg)
            self.atualizar_rotulos()

        def aplicar_captura(self, tipo, chave, idx):
            self.cancelar_timer()
            if tipo == "botao":
                for k in [k for k, v in self.cfg["botoes"].items() if v == chave]:
                    del self.cfg["botoes"][k]
                self.cfg["botoes"][str(idx)] = chave
            elif tipo == "eixo":
                self.cfg["eixos"][chave] = idx
            elif tipo == "hat":
                self.cfg["dpad_hat"] = idx
            elif tipo == "dpad_botao":
                self.cfg["dpad_botoes"][chave] = idx
                self.cfg["dpad_hat"] = None   # D-pad por botões substitui o hat
            salvar_config(self.cfg)
            self.atualizar_rotulos()
            self.var_msg.set("Mapeado! (índice %d). Salvo automaticamente." % idx)

        def restaurar(self):
            if messagebox.askyesno("Restaurar padrão", "Voltar todos os mapeamentos ao padrão?"):
                self.cfg.clear()
                self.cfg.update(json.loads(json.dumps(CONFIG_PADRAO)))
                salvar_config(self.cfg)
                self.atualizar_rotulos()
                for k, v in self.var_inv.items():
                    v.set(self.cfg["inverter"][k])
                self.var_faixa.set(self.cfg["faixa_gatilhos"])
                self.var_msg.set("Configuração restaurada.")

        def _mudou_inv(self, chave):
            self.cfg["inverter"][chave] = bool(self.var_inv[chave].get())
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
            while True:
                try:
                    msg = self.fila.get_nowait()
                except queue.Empty:
                    break
                tipo = msg[0]
                if tipo == "status":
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
            self.after(50, self.processar_fila)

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
