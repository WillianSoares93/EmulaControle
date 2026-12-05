"""
Controle genérico -> DualShock 4 virtual (Windows)

Requisitos:
  1. Driver ViGEmBus instalado (https://github.com/nefarius/ViGEmBus/releases)
  2. pip install vgamepad pygame

Uso:
  python controle_ps4.py --descobrir   # mostra o índice de cada botão/eixo/hat
  python controle_ps4.py               # inicia o controle virtual
"""
import json
import os
import sys
import time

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
    # índice do botão físico -> nome do botão do DS4
    "botoes": {
        "0": "CROSS",
        "1": "CIRCLE",
        "2": "SQUARE",
        "3": "TRIANGLE",
        "4": "L1",
        "5": "R1",
        "6": "L2",
        "7": "R2",
        "8": "SHARE",
        "9": "OPTIONS",
        "10": "L3",
        "11": "R3",
        "12": "PS",
    },
    # índice do eixo físico (null = não usar)
    "eixos": {"lx": 0, "ly": 1, "rx": 2, "ry": 3, "l2": None, "r2": None},
    # inverter o sentido de algum eixo, se necessário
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


def carregar_config():
    if not os.path.exists(ARQUIVO_CONFIG):
        with open(ARQUIVO_CONFIG, "w", encoding="utf-8") as f:
            json.dump(CONFIG_PADRAO, f, indent=2, ensure_ascii=False)
        print(f"Criei {ARQUIVO_CONFIG} com valores padrão. Ajuste conforme o seu controle.")
        return json.loads(json.dumps(CONFIG_PADRAO))
    with open(ARQUIVO_CONFIG, encoding="utf-8") as f:
        cfg = json.load(f)
    # completa chaves que faltarem
    for chave, valor in CONFIG_PADRAO.items():
        cfg.setdefault(chave, valor)
    return cfg


# ---------------------------------------------------------------- utilidades
def abrir_joystick(indice):
    pygame.joystick.quit()
    pygame.joystick.init()
    while pygame.joystick.get_count() <= indice:
        print("Aguardando o controle físico... (conecte o USB)")
        time.sleep(1)
        pygame.joystick.quit()
        pygame.joystick.init()
    joy = pygame.joystick.Joystick(indice)
    print(f"Controle encontrado: {joy.get_name()}")
    print(f"  {joy.get_numbuttons()} botões, {joy.get_numaxes()} eixos, {joy.get_numhats()} hats")
    return joy


def zona_morta(valor, limite):
    if abs(valor) < limite:
        return 0.0
    # reescala para não "pular" ao sair da zona morta
    sinal = 1.0 if valor > 0 else -1.0
    return sinal * (abs(valor) - limite) / (1.0 - limite)


def ler_eixo(joy, indice, inverter=False):
    if indice is None or indice >= joy.get_numaxes():
        return 0.0
    v = joy.get_axis(indice)
    return -v if inverter else v


# ---------------------------------------------------------------- modo descobrir
def modo_descobrir(cfg):
    joy = abrir_joystick(cfg["indice_joystick"])
    print("\nMexa nos botões/analógicos. Ctrl+C para sair.\n")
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
                    print(f"BOTÃO {i}: {'pressionado' if v else 'solto'}")
            for i in range(joy.get_numaxes()):
                v = joy.get_axis(i)
                if abs(v - eixos[i]) > 0.25:
                    eixos[i] = v
                    print(f"EIXO  {i}: {v:+.2f}")
            for i in range(joy.get_numhats()):
                v = joy.get_hat(i)
                if v != hats[i]:
                    hats[i] = v
                    print(f"HAT   {i}: {v}")
            time.sleep(0.01)
    except KeyboardInterrupt:
        print("\nSaindo.")


# ---------------------------------------------------------------- modo principal
def modo_executar(cfg):
    joy = abrir_joystick(cfg["indice_joystick"])
    virtual = vg.VDS4Gamepad()
    print("Controle DualShock 4 virtual criado. Ctrl+C para encerrar.")

    botoes = {int(k): v.upper() for k, v in cfg["botoes"].items()}
    eixos = cfg["eixos"]
    inv = cfg["inverter"]
    zm = cfg["zona_morta"]
    dpad_btn = cfg["dpad_botoes"]
    gat_0a1 = cfg["faixa_gatilhos"] == "0a1"
    intervalo = 1.0 / cfg["frequencia_hz"]

    def gatilho(chave):
        idx = eixos.get(chave)
        if idx is None:
            return None
        v = ler_eixo(joy, idx)
        v = v if gat_0a1 else (v + 1.0) / 2.0
        return max(0.0, min(1.0, v))

    try:
        while True:
            inicio = time.perf_counter()
            pygame.event.pump()

            # controle desconectado? tenta reconectar
            if not joy.get_init() or pygame.joystick.get_count() <= cfg["indice_joystick"]:
                virtual.reset()
                virtual.update()
                joy = abrir_joystick(cfg["indice_joystick"])
                continue

            # --- botões
            for idx, nome in botoes.items():
                if idx >= joy.get_numbuttons():
                    continue
                apertado = joy.get_button(idx)
                if nome in BOTOES_DS4:
                    if apertado:
                        virtual.press_button(BOTOES_DS4[nome])
                    else:
                        virtual.release_button(BOTOES_DS4[nome])
                elif nome in ESPECIAIS_DS4:
                    if apertado:
                        virtual.press_special_button(ESPECIAIS_DS4[nome])
                    else:
                        virtual.release_special_button(ESPECIAIS_DS4[nome])

            # --- analógicos
            lx = zona_morta(ler_eixo(joy, eixos["lx"], inv["lx"]), zm)
            ly = zona_morta(ler_eixo(joy, eixos["ly"], inv["ly"]), zm)
            rx = zona_morta(ler_eixo(joy, eixos["rx"], inv["rx"]), zm)
            ry = zona_morta(ler_eixo(joy, eixos["ry"], inv["ry"]), zm)
            virtual.left_joystick_float(lx, ly)
            virtual.right_joystick_float(rx, ry)

            # --- gatilhos analógicos (se existirem como eixo)
            l2 = gatilho("l2")
            r2 = gatilho("r2")
            if l2 is not None:
                virtual.left_trigger_float(l2)
            elif "L2" in botoes.values():
                idx = next(k for k, v in botoes.items() if v == "L2")
                virtual.left_trigger_float(1.0 if joy.get_button(idx) else 0.0)
            if r2 is not None:
                virtual.right_trigger_float(r2)
            elif "R2" in botoes.values():
                idx = next(k for k, v in botoes.items() if v == "R2")
                virtual.right_trigger_float(1.0 if joy.get_button(idx) else 0.0)

            # --- D-pad
            if cfg["dpad_hat"] is not None and cfg["dpad_hat"] < joy.get_numhats():
                x, y = joy.get_hat(cfg["dpad_hat"])
            else:
                def p(chave):
                    i = dpad_btn.get(chave)
                    return i is not None and i < joy.get_numbuttons() and joy.get_button(i)
                x = int(bool(p("direita"))) - int(bool(p("esquerda")))
                y = int(bool(p("cima"))) - int(bool(p("baixo")))
            virtual.directional_pad(DPAD[(x, y)])

            virtual.update()

            # mantém a frequência de atualização
            restante = intervalo - (time.perf_counter() - inicio)
            if restante > 0:
                time.sleep(restante)
    except KeyboardInterrupt:
        print("\nEncerrando...")
    finally:
        virtual.reset()
        virtual.update()


def main():
    pygame.init()
    pygame.joystick.init()
    cfg = carregar_config()
    if "--config" in sys.argv:
        os.startfile(ARQUIVO_CONFIG)  # abre o config.json no editor padrão
    elif "--descobrir" in sys.argv:
        modo_descobrir(cfg)
    else:
        modo_executar(cfg)


if __name__ == "__main__":
    main()
