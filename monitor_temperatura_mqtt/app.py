"""
Monitor de temperatura - painel Streamlit para o ESP32 + DHT11.

- Le as linhas que o ESP32 imprime pela USB (porta serial) ou publica pela internet (MQTT)
- Salva leituras e ocorrencias em SQLite (monitor_temperatura.db)
- Envia o novo limite do alarme para o ESP32 (comando L27.5)
- Tem modo demonstracao para testar sem a placa

Rodar:  streamlit run app.py
"""
import io
import math
import random
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

try:
    import serial
    from serial.tools import list_ports
except ImportError:  # pyserial nao instalado
    serial = None
    list_ports = None

try:
    from openpyxl.styles import Font
except ImportError:  # openpyxl nao instalado (necessario para baixar Excel)
    Font = None

try:
    import paho.mqtt.client as paho
except ImportError:  # paho-mqtt nao instalado
    paho = None

BROKER = "broker.hivemq.com"
CANAL_PADRAO = "monitortemp/YOUR_BOARD_ID"

BASE = Path(__file__).parent
DB_PATH = BASE / "monitor_temperatura.db"
LIMITE_PADRAO = 26.0
HISTERESE = 0.5
ESCALA_MIN, ESCALA_MAX = 15.0, 40.0
SEM_DADOS_S = 10

RE_STATUS = re.compile(
    r"Atual:\s*(-?[\d.]+)\s*C\s*\|\s*Media:\s*(-?[\d.]+)\s*C\s*\|\s*Umidade:\s*([\d.]+)\s*%\s*\|\s*"
    r"Alarme:\s*(\w+)\s*\|\s*Buzzer:\s*(\w+)(?:\s*\|\s*Limite:\s*([\d.]+))?",
    re.IGNORECASE,
)
RE_CONFIRMA = re.compile(r"OK LIMITE\s+([\d.]+)", re.IGNORECASE)
RE_NUMERO = re.compile(r"(-?\d+(?:\.\d+)?)")


def br(valor, casas=1):
    return f"{valor:.{casas}f}".replace(".", ",")


# --------------------------------------------------------------------------
# Banco de dados
# --------------------------------------------------------------------------
class Banco:
    def __init__(self, caminho):
        self.con = sqlite3.connect(str(caminho), check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock:
            self.con.executescript(
                """
                CREATE TABLE IF NOT EXISTS leituras(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL, atual REAL, media REAL, umidade REAL,
                    alarme INTEGER, buzzer TEXT, limite REAL, origem TEXT);
                CREATE INDEX IF NOT EXISTS ix_leituras_ts ON leituras(ts);
                CREATE TABLE IF NOT EXISTS ocorrencias(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL, tipo TEXT, detalhe TEXT,
                    temperatura REAL, origem TEXT);
                CREATE INDEX IF NOT EXISTS ix_ocorrencias_ts ON ocorrencias(ts);
                CREATE TABLE IF NOT EXISTS config(chave TEXT PRIMARY KEY, valor TEXT);
                """
            )
            self.con.commit()

    def executar(self, sql, params=()):
        with self.lock:
            self.con.execute(sql, params)
            self.con.commit()

    def consultar(self, sql, params=()):
        with self.lock:
            return pd.read_sql_query(sql, self.con, params=params)

    def get_config(self, chave, padrao=None):
        with self.lock:
            linha = self.con.execute("SELECT valor FROM config WHERE chave=?", (chave,)).fetchone()
        return linha[0] if linha else padrao

    def set_config(self, chave, valor):
        self.executar(
            "INSERT INTO config(chave, valor) VALUES(?, ?) "
            "ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
            (chave, str(valor)),
        )

    def limpar(self):
        with self.lock:
            self.con.execute("DELETE FROM leituras")
            self.con.execute("DELETE FROM ocorrencias")
            self.con.commit()


# --------------------------------------------------------------------------
# Simulador: imprime exatamente as mesmas linhas que o main.py do ESP32
# --------------------------------------------------------------------------
class SimuladorESP:
    def __init__(self, limite):
        self.limite = limite
        self.historico = []
        self.alarme = False
        self.mudo = False
        self.t0 = time.time()
        self.pendentes = []
        self.lock = threading.Lock()

    def comando(self, cmd):
        cmd = cmd.strip()
        with self.lock:
            if cmd.lower() == "m":
                self.mudo = not self.mudo
                self.pendentes.append(
                    "Buzzer mudo (LED e tela continuam avisando)" if self.mudo else "Buzzer reativado"
                )
            elif cmd[:1].upper() == "L":
                try:
                    self.limite = float(cmd[1:])
                    self.pendentes.append("OK LIMITE {:.1f}".format(self.limite))
                except ValueError:
                    self.pendentes.append("ERRO LIMITE invalido")

    def passo(self):
        t = time.time() - self.t0
        temp = round(25.6 + 2.4 * math.sin(t / 45) + random.uniform(-0.3, 0.3), 1)
        umid = round(66 + 6 * math.sin(t / 70 + 1) + random.uniform(-1, 1))
        self.historico = (self.historico + [temp])[-3:]
        media = sum(self.historico) / len(self.historico)
        with self.lock:
            linhas, self.pendentes = self.pendentes, []
        if not self.alarme and media >= self.limite:
            self.alarme = True
            linhas.append(">>> ALERTA: temperatura chegou em {:.1f} C".format(media))
        elif self.alarme and media < self.limite - HISTERESE:
            self.alarme = False
            linhas.append(">>> Temperatura normalizada")
        linhas.append(
            "Atual: {:.1f} C | Media: {:.1f} C | Umidade: {:.0f} % | Alarme: {} | Buzzer: {} | Limite: {:.1f}".format(
                temp, media, umid,
                "ATIVO" if self.alarme else "desligado",
                "mudo" if self.mudo else "ligado",
                self.limite,
            )
        )
        return linhas


# --------------------------------------------------------------------------
# Monitor: conexao (serial ou demo), leitura em segundo plano e gravacao
# --------------------------------------------------------------------------
class Monitor:
    def __init__(self, banco):
        self.banco = banco
        self.lock_envio = threading.Lock()
        self.ser = None
        self.sim = None
        self.thread = None
        self.parar_evt = threading.Event()
        self.modo = None          # "mqtt", "serial", "demo" ou None
        self.mqtt = None
        self.mqtt_conectado = False
        self.esp_online = None    # None = ainda nao sabemos, True/False = aviso do ESP32
        self.canal = banco.get_config("canal", CANAL_PADRAO)
        self.porta = None
        self.erro = None
        self.ultimo = None
        self.ultimo_ts = None
        self.buzzer_mudo = False
        self.ultimo_envio_limite = 0.0
        self.limite_desejado = float(banco.get_config("limite", LIMITE_PADRAO))

    @property
    def conectado(self):
        if self.modo == "mqtt":
            return self.mqtt is not None and self.mqtt_conectado
        return self.thread is not None and self.thread.is_alive()

    # ---- conexao ----
    def conectar_mqtt(self, canal):
        self.desconectar()
        canal = canal.strip().strip("/")
        if paho is None:
            self.erro = "O pacote paho-mqtt não está instalado. Rode: pip install paho-mqtt"
            return
        if not canal:
            self.erro = "Informe o canal do ESP32 (ex.: monitortemp/YOUR_BOARD_ID)."
            return
        self.canal = canal
        self.banco.set_config("canal", canal)
        cli = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id="painel-" + uuid.uuid4().hex[:8])
        cli.on_connect = self._mqtt_on_connect
        cli.on_disconnect = self._mqtt_on_disconnect
        cli.on_message = self._mqtt_on_message
        cli.reconnect_delay_set(1, 30)
        self.mqtt, self.modo, self.erro = cli, "mqtt", None
        self.mqtt_conectado, self.esp_online = False, None
        self._ocorrencia("Conexão", f"Conectando ao canal {canal} pela internet")
        cli.connect_async(BROKER, 1883, keepalive=30)
        cli.loop_start()

    def _mqtt_on_connect(self, cli, userdata, flags, reason_code, properties=None):
        if cli is not self.mqtt or reason_code.is_failure:
            return
        self.mqtt_conectado = True
        cli.subscribe(f"{self.canal}/linha")
        cli.subscribe(f"{self.canal}/online")

    def _mqtt_on_disconnect(self, cli, userdata, flags, reason_code, properties=None):
        if cli is self.mqtt:
            self.mqtt_conectado = False

    def _mqtt_on_message(self, cli, userdata, msg):
        if cli is not self.mqtt:
            return
        texto = msg.payload.decode("utf-8", errors="ignore").strip()
        if msg.topic.endswith("/online"):
            novo = texto == "1"
            if novo != self.esp_online:
                self.esp_online = novo
                self._ocorrencia("ESP32 online" if novo else "ESP32 offline",
                                 "O ESP32 apareceu na internet" if novo else "O ESP32 saiu da internet",
                                 origem="internet")
        elif msg.topic.endswith("/linha"):
            self.processar(texto, "internet")

    def conectar_serial(self, porta, baud=115200):
        self.desconectar()
        if serial is None:
            self.erro = "O pacote pyserial não está instalado. Rode: pip install pyserial"
            return
        try:
            s = serial.Serial()
            s.port = porta
            s.baudrate = baud
            s.timeout = 1
            s.dtr = False   # evita reiniciar o ESP32 ao abrir a porta
            s.rts = False
            s.open()
        except Exception as e:
            self.erro = f"Não foi possível abrir {porta}: {e}. Feche o Thonny e tente de novo."
            return
        self.ser, self.modo, self.porta, self.erro = s, "serial", porta, None
        self._ocorrencia("Conexão", f"Conectado ao ESP32 em {porta}")
        self._iniciar_thread(self._loop_serial)

    def iniciar_demo(self):
        self.desconectar()
        self.sim = SimuladorESP(self.limite_desejado)
        self.modo, self.porta, self.erro = "demo", None, None
        self._ocorrencia("Conexão", "Modo demonstração iniciado")
        self._iniciar_thread(self._loop_demo)

    def desconectar(self):
        if self.thread is not None:
            self.parar_evt.set()
            self.thread.join(timeout=3)
        self.thread = None
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None
        if self.mqtt is not None:
            cli, self.mqtt = self.mqtt, None
            try:
                cli.disconnect()
                cli.loop_stop()
            except Exception:
                pass
        self.mqtt_conectado, self.esp_online = False, None
        if self.modo:
            self._ocorrencia("Conexão", "Desconectado pelo painel")
        self.sim, self.modo, self.porta = None, None, None

    def _iniciar_thread(self, alvo):
        self.parar_evt = threading.Event()
        self.thread = threading.Thread(target=alvo, daemon=True)
        self.thread.start()

    # ---- comandos para o ESP32 ----
    def enviar(self, cmd):
        if self.modo == "demo" and self.sim:
            self.sim.comando(cmd)
            return True
        if self.modo == "mqtt" and self.mqtt is not None and self.mqtt_conectado:
            try:
                self.mqtt.publish(f"{self.canal}/comando", cmd.strip())
                return True
            except Exception as e:
                self.erro = f"Falha ao enviar o comando: {e}"
        if self.modo == "serial" and self.ser:
            try:
                with self.lock_envio:
                    self.ser.write((cmd.strip() + "\n").encode())
                return True
            except Exception as e:
                self.erro = f"Falha ao enviar o comando: {e}"
        return False

    def definir_limite(self, valor):
        self.limite_desejado = round(float(valor), 1)
        self.banco.set_config("limite", self.limite_desejado)
        self.ultimo_envio_limite = time.time()
        return self.enviar("L{:.1f}".format(self.limite_desejado))

    # ---- laços de leitura ----
    def _loop_serial(self):
        while not self.parar_evt.is_set():
            try:
                bruto = self.ser.readline()
            except Exception as e:
                self.erro = f"A conexão com {self.porta} caiu: {e}"
                self._ocorrencia("Conexão", "Conexão serial perdida")
                break
            if bruto:
                self.processar(bruto.decode("utf-8", errors="ignore").strip(), "esp32")

    def _loop_demo(self):
        while not self.parar_evt.is_set():
            for linha in self.sim.passo():
                self.processar(linha, "demo")
            self.parar_evt.wait(2)

    # ---- interpretacao das linhas ----
    def processar(self, linha, origem):
        if not linha:
            return
        m = RE_STATUS.search(linha)
        if m:
            agora = datetime.now()
            dados = {
                "atual": float(m.group(1)),
                "media": float(m.group(2)),
                "umidade": float(m.group(3)),
                "alarme": m.group(4).strip().upper() == "ATIVO",
                "buzzer": m.group(5).strip().lower(),
                "limite": float(m.group(6)) if m.group(6) else None,
            }
            self.ultimo, self.ultimo_ts = dados, agora
            self.buzzer_mudo = dados["buzzer"] == "mudo"
            self.banco.executar(
                "INSERT INTO leituras(ts, atual, media, umidade, alarme, buzzer, limite, origem) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (agora.isoformat(timespec="seconds"), dados["atual"], dados["media"], dados["umidade"],
                 int(dados["alarme"]), dados["buzzer"], dados["limite"], origem),
            )
            # Se o ESP32 reiniciou e voltou ao limite padrao, reenvia o limite escolhido no painel
            lim = dados["limite"]
            if lim is not None and abs(lim - self.limite_desejado) > 0.05 \
                    and time.time() - self.ultimo_envio_limite > 6:
                self.ultimo_envio_limite = time.time()
                self.enviar("L{:.1f}".format(self.limite_desejado))
            return

        temp = self.ultimo["atual"] if self.ultimo else None
        if linha.startswith(">>> ALERTA"):
            n = RE_NUMERO.search(linha)
            valor = float(n.group(1)) if n else temp
            self._ocorrencia("Alarme disparou",
                             f"Média chegou a {br(valor)} °C, acima do limite", valor, origem)
        elif "normalizada" in linha:
            self._ocorrencia("Temperatura normalizada",
                             "Média voltou para abaixo do limite", temp, origem)
        elif linha.startswith("Falha na leitura"):
            self._ocorrencia("Falha de leitura", "O DHT11 não respondeu após 3 tentativas", None, origem)
        elif RE_CONFIRMA.search(linha):
            v = float(RE_CONFIRMA.search(linha).group(1))
            self._ocorrencia("Limite alterado", f"ESP32 confirmou o novo limite de {br(v)} °C", temp, origem)
        elif linha.startswith("ERRO LIMITE"):
            self._ocorrencia("Limite recusado", linha, temp, origem)
        elif linha.startswith("Buzzer mudo"):
            self.buzzer_mudo = True
            self._ocorrencia("Buzzer silenciado", "LED e tela continuam avisando", temp, origem)
        elif linha.startswith("Buzzer reativado"):
            self.buzzer_mudo = False
            self._ocorrencia("Buzzer reativado", "Buzzer volta a tocar no alarme", temp, origem)
        elif linha.startswith("Parado"):
            self._ocorrencia("Monitor parado", "O programa no ESP32 foi encerrado", temp, origem)
        elif "Traceback" in linha or "Error" in linha:
            self._ocorrencia("Erro no ESP32", linha[:200], temp, origem)

    def _ocorrencia(self, tipo, detalhe, temperatura=None, origem=None):
        self.banco.executar(
            "INSERT INTO ocorrencias(ts, tipo, detalhe, temperatura, origem) VALUES(?,?,?,?,?)",
            (datetime.now().isoformat(timespec="seconds"), tipo, detalhe, temperatura, origem or self.modo),
        )


@st.cache_resource
def obter_monitor():
    return Monitor(Banco(DB_PATH))


# --------------------------------------------------------------------------
# Interface
# --------------------------------------------------------------------------
st.set_page_config(page_title="Monitor de temperatura", page_icon="🌡️", layout="wide")
mon = obter_monitor()

st.markdown(
    """
<style>
@import url('https://fonts.googleapis.com/css2?family=Barlow:wght@400;500;600&family=Barlow+Condensed:wght@500;600&display=swap');
:root {
  --tinta: #17252E; --nevoa: #EEF2F3; --painel: #FFFFFF; --petroleo: #0E6E78;
  --oxido: #B8321F; --oxido-claro: #FBECE8; --cinza: #5F7480; --linha: #D3DCE0;
}
html, body, [data-testid="stAppViewContainer"], [data-testid="stSidebar"] { font-family: 'Barlow', sans-serif; }
h1, h2, h3 { font-family: 'Barlow Condensed', sans-serif !important; color: var(--tinta); }
.block-container { padding-top: 2rem; max-width: 1200px; }
.cab { display: flex; justify-content: space-between; align-items: flex-end; gap: 1rem; flex-wrap: wrap;
       border-bottom: 2px solid var(--tinta); padding-bottom: .7rem; margin-bottom: 1.4rem; }
.cab h1 { margin: 0; padding: 0; font-size: 2.3rem; font-weight: 600; line-height: 1; }
.cab .sub { color: var(--cinza); font-size: .98rem; margin-top: .35rem; }
.con { font-size: .92rem; color: var(--cinza); display: flex; align-items: center; gap: .5rem; }
.con .ponto { width: .62rem; height: .62rem; border-radius: 50%; background: #9AA9B1; }
.con.ok .ponto { background: var(--petroleo); }
.con.erro .ponto { background: var(--oxido); }
.status { background: var(--painel); border-left: 10px solid var(--petroleo); padding: 1.5rem 1.9rem;
          display: grid; grid-template-columns: minmax(230px, auto) 1fr; gap: 2.2rem; align-items: center; }
.status.alarme { border-left-color: var(--oxido); background: var(--oxido-claro); }
.numero { font-family: 'Barlow Condensed', sans-serif; font-weight: 600; line-height: .9;
          font-size: clamp(4.5rem, 10vw, 7.5rem); color: var(--tinta); font-variant-numeric: tabular-nums; }
.numero small { font-size: .38em; font-weight: 500; color: var(--cinza); margin-left: .12em; }
.status.alarme .numero { color: var(--oxido); }
.estado { font-family: 'Barlow Condensed', sans-serif; font-size: 1.7rem; font-weight: 600;
          color: var(--petroleo); margin-bottom: .2rem; }
.status.alarme .estado { color: var(--oxido); }
.explica { color: var(--tinta); font-size: 1.02rem; max-width: 60ch; }
.aviso { color: var(--oxido); font-size: .92rem; margin-top: .35rem; }
.escala { position: relative; height: 14px; border-radius: 7px; margin-top: 2.1rem;
          background: linear-gradient(90deg, #3A7CA5 0%, #0E6E78 35%, #D9A21B 65%, #B8321F 100%); }
.escala .lim { position: absolute; top: -7px; bottom: -7px; width: 2px; background: var(--tinta); }
.escala .lim span { position: absolute; top: -1.5rem; left: 50%; transform: translateX(-50%);
                    font-size: .82rem; white-space: nowrap; color: var(--tinta); }
.escala .agora { position: absolute; top: 50%; width: 22px; height: 22px; border-radius: 50%;
                 background: var(--painel); border: 4px solid var(--tinta); transform: translate(-50%, -50%); }
.status.alarme .escala .agora { border-color: var(--oxido); animation: pulso 1.4s ease-in-out infinite; }
@keyframes pulso { 0%, 100% { box-shadow: 0 0 0 0 rgba(184,50,31,.45); }
                   50% { box-shadow: 0 0 0 10px rgba(184,50,31,0); } }
@media (prefers-reduced-motion: reduce) { .status.alarme .escala .agora { animation: none; } }
.marcas { display: flex; justify-content: space-between; font-size: .8rem; color: var(--cinza);
          margin-top: .5rem; font-variant-numeric: tabular-nums; }
.dados { display: grid; grid-template-columns: repeat(4, 1fr); margin: 1.2rem 0 1.8rem;
         border-top: 1px solid var(--linha); border-bottom: 1px solid var(--linha); }
.dados > div { padding: .8rem 1.1rem; border-right: 1px solid var(--linha); }
.dados > div:last-child { border-right: none; }
.dados .rot { font-size: .86rem; color: var(--cinza); }
.dados .val { font-family: 'Barlow Condensed', sans-serif; font-size: 1.75rem; font-weight: 600;
              color: var(--tinta); font-variant-numeric: tabular-nums; }
.vazio { background: var(--painel); border-left: 10px solid #9AA9B1; padding: 1.8rem 1.9rem; }
.vazio .estado { color: var(--tinta); }
@media (max-width: 760px) {
  .status { grid-template-columns: 1fr; gap: 1.2rem; }
  .dados { grid-template-columns: repeat(2, 1fr); }
  .dados > div:nth-child(2) { border-right: none; }
}
</style>
""",
    unsafe_allow_html=True,
)


def pos(valor):
    pct = (valor - ESCALA_MIN) / (ESCALA_MAX - ESCALA_MIN) * 100
    return max(0.0, min(100.0, pct))


# ------------------------------ Barra lateral ------------------------------
with st.sidebar:
    st.header("Conexão")
    opcoes_origem = ["ESP32 pela internet (Wi-Fi)", "ESP32 pela USB", "Demonstração (sem placa)"]
    origem = st.radio(
        "Origem dos dados",
        opcoes_origem,
        index={"mqtt": 0, "serial": 1, "demo": 2}.get(mon.modo, 0),
    )
    if origem == opcoes_origem[0]:
        if paho is None:
            st.error("O pacote paho-mqtt não está instalado. Rode: pip install paho-mqtt")
        canal_digitado = st.text_input("Canal do ESP32", value=mon.canal)
        c1, c2 = st.columns(2)
        if c1.button("Conectar", type="primary", width="stretch"):
            mon.conectar_mqtt(canal_digitado)
            st.rerun()
        if c2.button("Desconectar", width="stretch", disabled=mon.modo is None):
            mon.desconectar()
            st.rerun()
        st.caption("O ESP32 mostra o canal dele ao ligar, no Thonny. Não precisa de cabo USB nem de Thonny aberto.")
    elif origem == "ESP32 pela USB":
        portas = list(list_ports.comports()) if list_ports else []
        if not portas:
            st.info("Nenhuma porta encontrada. Conecte o ESP32 pelo cabo USB e atualize.")
            st.button("Atualizar portas", width="stretch")
        else:
            opcoes = [p.device for p in portas]
            rotulos = {p.device: f"{p.device} - {p.description}" for p in portas}
            porta = st.selectbox(
                "Porta", opcoes, format_func=lambda d: rotulos.get(d, d),
                index=opcoes.index(mon.porta) if mon.porta in opcoes else 0,
            )
            c1, c2 = st.columns(2)
            if c1.button("Conectar", type="primary", width="stretch"):
                mon.conectar_serial(porta)
                st.rerun()
            if c2.button("Desconectar", width="stretch", disabled=not mon.conectado):
                mon.desconectar()
                st.rerun()
        st.caption("Feche o Thonny antes de conectar: só um programa pode usar a porta por vez.")
    else:
        c1, c2 = st.columns(2)
        if c1.button("Iniciar", type="primary", width="stretch"):
            mon.iniciar_demo()
            st.rerun()
        if c2.button("Parar", width="stretch", disabled=not mon.conectado):
            mon.desconectar()
            st.rerun()
        st.caption("Gera leituras simuladas no mesmo formato do ESP32 para testar o painel.")
    if mon.erro:
        st.error(mon.erro)

    st.header("Limite do alarme")
    novo_limite = st.number_input(
        "Disparar a partir de (°C)", min_value=10.0, max_value=50.0,
        value=float(mon.limite_desejado), step=0.5, format="%.1f",
    )
    if st.button("Aplicar limite", type="primary", width="stretch", disabled=not mon.conectado):
        if mon.definir_limite(novo_limite):
            st.success(f"Limite de {br(novo_limite)} °C enviado. A confirmação do ESP32 aparece em Ocorrências.")
    st.caption(f"O alarme desliga quando a média fica {br(HISTERESE)} °C abaixo do limite.")

    st.header("Buzzer")
    if st.button("Reativar buzzer" if mon.buzzer_mudo else "Silenciar buzzer",
                 width="stretch", disabled=not mon.conectado):
        mon.enviar("m")
        time.sleep(0.5)
        st.rerun()

    st.header("Dados salvos")
    st.caption(f"Arquivo: {DB_PATH.name}")
    confirmar = st.checkbox("Quero apagar todo o histórico")
    if st.button("Apagar histórico", width="stretch", disabled=not confirmar):
        mon.banco.limpar()
        st.rerun()


# ------------------------------ Painel principal ------------------------------
@st.fragment(run_every=2)
def painel():
    u = mon.ultimo
    limite = (u or {}).get("limite") or mon.limite_desejado

    if mon.modo == "mqtt":
        if not mon.mqtt_conectado:
            classe_con, texto_con = "", "Conectando ao servidor pela internet..."
        elif mon.esp_online is True:
            classe_con, texto_con = "ok", "ESP32 online pela internet"
        elif mon.esp_online is False:
            classe_con, texto_con = "erro", "ESP32 offline: confira o Wi-Fi da placa"
        else:
            classe_con, texto_con = "", "Aguardando o ESP32 aparecer na internet"
    elif mon.conectado:
        classe_con = "ok"
        texto_con = f"Conectado ao ESP32 em {mon.porta}" if mon.modo == "serial" else "Modo demonstração"
    elif mon.erro:
        classe_con, texto_con = "erro", "Conexão interrompida"
    else:
        classe_con, texto_con = "", "Desconectado"

    st.markdown(
        f"""<div class="cab"><div><h1>Monitor de temperatura</h1>
        <div class="sub">ESP32 com sensor DHT11, alarme a partir de {br(limite)} °C</div></div>
        <div class="con {classe_con}"><span class="ponto"></span>{texto_con}</div></div>""",
        unsafe_allow_html=True,
    )

    if u is None:
        st.markdown(
            """<div class="vazio"><div class="estado">Nenhuma leitura recebida ainda</div>
            <div class="explica">Conecte o ESP32 pela barra lateral, ou inicie o modo demonstração
            para ver o painel funcionando.</div></div>""",
            unsafe_allow_html=True,
        )
    else:
        alarme = u["alarme"]
        segundos = int((datetime.now() - mon.ultimo_ts).total_seconds())
        if alarme:
            estado = "Alarme ativo"
            explica = (f"A média de {br(u['media'])} °C passou do limite de {br(limite)} °C. "
                       f"O alarme desliga quando ela ficar abaixo de {br(limite - HISTERESE)} °C.")
        else:
            estado = "Temperatura normal"
            explica = f"A média de {br(u['media'])} °C está abaixo do limite de {br(limite)} °C."
        aviso = ""
        if segundos > SEM_DADOS_S:
            aviso = (f'<div class="aviso">Última leitura há {segundos} s. '
                     f'Confira se o ESP32 está ligado e conectado.</div>')
        st.markdown(
            f"""<div class="status {'alarme' if alarme else ''}">
              <div class="numero">{br(u['atual'])}<small>°C</small></div>
              <div>
                <div class="estado">{estado}</div>
                <div class="explica">{explica}</div>{aviso}
                <div class="escala">
                  <div class="lim" style="left:{pos(limite):.1f}%"><span>limite {br(limite)} °C</span></div>
                  <div class="agora" style="left:{pos(u['atual']):.1f}%"></div>
                </div>
                <div class="marcas"><span>{ESCALA_MIN:.0f} °C</span><span>{(ESCALA_MIN + ESCALA_MAX) / 2:.1f} °C</span>
                <span>{ESCALA_MAX:.0f} °C</span></div>
              </div>
            </div>
            <div class="dados">
              <div><div class="rot">Média das últimas 3</div><div class="val">{br(u['media'])} °C</div></div>
              <div><div class="rot">Umidade</div><div class="val">{u['umidade']:.0f}%</div></div>
              <div><div class="rot">Buzzer</div><div class="val">{'Mudo' if u['buzzer'] == 'mudo' else 'Ligado'}</div></div>
              <div><div class="rot">Última leitura</div><div class="val">{mon.ultimo_ts:%H:%M:%S}</div></div>
            </div>""",
            unsafe_allow_html=True,
        )

    aba_hist, aba_oc, aba_leit = st.tabs(["Histórico", "Ocorrências", "Leituras salvas"])

    with aba_hist:
        janelas = {"15 min": 15, "1 hora": 60, "6 horas": 360, "24 horas": 1440}
        escolha = st.radio("Período", list(janelas), horizontal=True, index=0, key="periodo")
        desde = (datetime.now() - timedelta(minutes=janelas[escolha])).isoformat(timespec="seconds")
        df = mon.banco.consultar(
            "SELECT ts, atual, media, alarme FROM leituras WHERE ts >= ? ORDER BY ts", (desde,)
        )
        if df.empty:
            st.info("Sem leituras neste período.")
        else:
            df["ts"] = pd.to_datetime(df["ts"])
            longo = df.melt(id_vars="ts", value_vars=["atual", "media"], var_name="serie", value_name="temp")
            longo["serie"] = longo["serie"].map({"atual": "Atual", "media": "Média"})
            dominio = ["Atual", "Média"]
            linhas = alt.Chart(longo).mark_line(strokeWidth=2).encode(
                x=alt.X("ts:T", title=None, axis=alt.Axis(format="%H:%M")),
                y=alt.Y("temp:Q", title="°C", scale=alt.Scale(zero=False)),
                color=alt.Color("serie:N", scale=alt.Scale(domain=dominio, range=["#17252E", "#0E6E78"]),
                                legend=alt.Legend(title=None, orient="top-left")),
                strokeDash=alt.StrokeDash("serie:N", scale=alt.Scale(domain=dominio, range=[[1, 0], [6, 4]]),
                                          legend=None),
                tooltip=[alt.Tooltip("ts:T", title="Hora", format="%H:%M:%S"),
                         alt.Tooltip("serie:N", title="Série"),
                         alt.Tooltip("temp:Q", title="°C", format=".1f")],
            )
            regra = alt.Chart(pd.DataFrame({"y": [limite]})).mark_rule(
                color="#B8321F", strokeDash=[4, 4], strokeWidth=1.5).encode(y="y:Q")
            pontos = alt.Chart(df[df["alarme"] == 1]).mark_circle(color="#B8321F", size=30).encode(
                x="ts:T", y="atual:Q")
            grafico = (linhas + regra + pontos).properties(height=320).configure_axis(
                labelFont="Barlow", titleFont="Barlow", labelColor="#5F7480", titleColor="#5F7480",
                gridColor="#E3E9EC", domainColor="#9AA9B1",
            ).configure_legend(labelFont="Barlow", labelColor="#17252E").configure_view(strokeWidth=0)
            st.altair_chart(grafico, width="stretch")
            st.caption("Linha tracejada vermelha: limite do alarme. Pontos vermelhos: leituras com alarme ativo.")

    with aba_oc:
        oc = mon.banco.consultar(
            "SELECT ts, tipo, detalhe, temperatura, origem FROM ocorrencias ORDER BY id DESC LIMIT 300"
        )
        if oc.empty:
            st.info("Nenhuma ocorrência registrada ainda. Alarmes, falhas e mudanças de limite aparecem aqui.")
        else:
            oc["ts"] = pd.to_datetime(oc["ts"]).dt.strftime("%d/%m/%Y %H:%M:%S")
            oc.columns = ["Data e hora", "Ocorrência", "Detalhe", "Temperatura (°C)", "Origem"]
            st.dataframe(oc, hide_index=True, width="stretch")
            if Font is None:
                st.error("O pacote openpyxl não está instalado. Rode: pip install openpyxl")
            else:
                st.download_button("Baixar ocorrências (Excel)", para_excel({"Ocorrências": oc}),
                                   "ocorrencias.xlsx", XLSX_MIME, key="dl_oc", on_click="ignore")

    with aba_leit:
        le = mon.banco.consultar(
            "SELECT ts, atual, media, umidade, alarme, buzzer, limite, origem FROM leituras "
            "ORDER BY id DESC LIMIT 500"
        )
        if le.empty:
            st.info("Nenhuma leitura salva ainda.")
        else:
            le["ts"] = pd.to_datetime(le["ts"]).dt.strftime("%d/%m/%Y %H:%M:%S")
            le["alarme"] = le["alarme"].map({1: "Ativo", 0: "Desligado"})
            le.columns = ["Data e hora", "Atual (°C)", "Média (°C)", "Umidade (%)", "Alarme",
                          "Buzzer", "Limite (°C)", "Origem"]
            st.dataframe(le, hide_index=True, width="stretch")
            if Font is None:
                st.error("O pacote openpyxl não está instalado. Rode: pip install openpyxl")
            else:
                st.download_button("Baixar leituras (Excel)", para_excel({"Leituras": le}),
                                   "leituras.xlsx", XLSX_MIME, key="dl_le", on_click="ignore")


# ------------------------------ Relatórios (Excel) ------------------------------
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
FREQUENCIAS = {"1 minuto": "1min", "5 minutos": "5min", "15 minutos": "15min",
               "30 minutos": "30min", "1 hora": "60min", "1 dia": "1D"}
METRICAS = {"Média": "mean", "Mínima": "min", "Máxima": "max", "Mediana": "median"}


def para_excel(abas):
    """Recebe {nome_da_aba: DataFrame} e devolve os bytes de um .xlsx formatado."""
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl", datetime_format="DD/MM/YYYY HH:MM:SS") as xw:
        for nome, df in abas.items():
            df.to_excel(xw, sheet_name=nome, index=False)
            ws = xw.sheets[nome]
            ws.freeze_panes = "A2"
            for coluna in ws.columns:
                tam = max(len(str(c.value)) if c.value is not None else 0 for c in coluna)
                ws.column_dimensions[coluna[0].column_letter].width = min(max(tam + 3, 12), 60)
            for c in ws[1]:
                c.font = Font(bold=True)
    return buf.getvalue()


def escolher_periodo(chave):
    """Datas e horas inicial/final. Devolve (inicio, fim) como datetime."""
    hoje = datetime.now().date()
    c1, c2, c3, c4 = st.columns(4)
    d1 = c1.date_input("Data inicial", value=hoje, key=f"{chave}_d1", format="DD/MM/YYYY")
    h1 = c2.time_input("Hora inicial", value=dtime(0, 0), key=f"{chave}_h1", step=60)
    d2 = c3.date_input("Data final", value=hoje, key=f"{chave}_d2", format="DD/MM/YYYY")
    h2 = c4.time_input("Hora final", value=dtime(23, 59), key=f"{chave}_h2", step=60)
    return datetime.combine(d1, h1), datetime.combine(d2, h2).replace(second=59)


def relatorio_temperaturas():
    st.subheader("Temperaturas em Excel")
    st.caption("Escolha o período e como os números devem ser calculados. O arquivo traz "
               "uma aba com os dados e outra com o resumo do período.")
    ini, fim = escolher_periodo("rt")
    if ini > fim:
        st.warning("A data e hora inicial precisam ser anteriores à final.")
        return

    tipo = st.radio("Tipo de relatório", ["Agrupado por intervalo", "Todas as leituras (uma linha por leitura)"],
                    horizontal=True, key="rt_tipo")
    agrupar = tipo.startswith("Agrupado")
    freq_nome, metricas, com_umid, com_alarmes = None, [], False, False
    if agrupar:
        c1, c2 = st.columns([1, 2])
        freq_nome = c1.selectbox("Intervalo", list(FREQUENCIAS), index=3, key="rt_freq")
        metricas = c2.multiselect("Métricas da temperatura", list(METRICAS),
                                  default=["Média", "Mínima", "Máxima"], key="rt_metricas")
        c3, c4 = st.columns(2)
        com_umid = c3.checkbox("Incluir umidade média", value=True, key="rt_umid")
        com_alarmes = c4.checkbox("Incluir quantidade de leituras com alarme", value=True, key="rt_alarmes")
        if not metricas:
            st.warning("Escolha ao menos uma métrica.")
            return

    bruto = mon.banco.consultar(
        "SELECT ts, atual, media, umidade, alarme, buzzer, limite, origem FROM leituras "
        "WHERE ts BETWEEN ? AND ? ORDER BY ts",
        (ini.isoformat(timespec="seconds"), fim.isoformat(timespec="seconds")),
    )
    if bruto.empty:
        st.info("Nenhuma leitura neste período.")
        return
    bruto["ts"] = pd.to_datetime(bruto["ts"])

    if agrupar:
        g = bruto.set_index("ts").resample(FREQUENCIAS[freq_nome])
        dados = pd.DataFrame({"Leituras": g["atual"].count()})
        for m in metricas:
            dados[f"Temp. {m.lower()} (°C)"] = g["atual"].agg(METRICAS[m]).round(2)
        if com_umid:
            dados["Umidade média (%)"] = g["umidade"].mean().round(1)
        if com_alarmes:
            dados["Leituras com alarme"] = g["alarme"].sum().astype(int)
        dados = dados[dados["Leituras"] > 0].reset_index().rename(columns={"ts": "Início do intervalo"})
        cols = ["Início do intervalo", "Leituras"] + [c for c in dados.columns if c not in ("Início do intervalo", "Leituras")]
        dados = dados[cols]
    else:
        dados = bruto.rename(columns={
            "ts": "Data e hora", "atual": "Temperatura (°C)", "media": "Média das últimas 3 (°C)",
            "umidade": "Umidade (%)", "alarme": "Alarme", "buzzer": "Buzzer",
            "limite": "Limite (°C)", "origem": "Origem"})
        dados["Alarme"] = dados["Alarme"].map({1: "Ativo", 0: "Desligado"})

    resumo = pd.DataFrame({
        "Item": ["Período inicial", "Período final", "Tipo de relatório", "Intervalo",
                 "Total de leituras", "Temperatura mínima (°C)", "Temperatura máxima (°C)",
                 "Temperatura média (°C)", "Umidade média (%)", "Leituras com alarme", "Gerado em"],
        "Valor": [ini.strftime("%d/%m/%Y %H:%M"), fim.strftime("%d/%m/%Y %H:%M"),
                  tipo, freq_nome or "-", len(bruto),
                  round(bruto["atual"].min(), 1), round(bruto["atual"].max(), 1),
                  round(bruto["atual"].mean(), 2), round(bruto["umidade"].mean(), 1),
                  int(bruto["alarme"].sum()), datetime.now().strftime("%d/%m/%Y %H:%M:%S")],
    })

    st.caption(f"{len(bruto)} leituras no período · {len(dados)} linhas no relatório "
               f"(prévia das primeiras 200)")
    previa = dados.head(200).copy()
    for col in previa.select_dtypes("datetime").columns:
        previa[col] = previa[col].dt.strftime("%d/%m/%Y %H:%M:%S")
    st.dataframe(previa, hide_index=True, width="stretch")
    if Font is None:
        st.error("O pacote openpyxl não está instalado. Rode: pip install openpyxl")
        return
    st.download_button(
        "Baixar Excel das temperaturas",
        para_excel({"Temperaturas": dados, "Resumo": resumo}),
        f"temperaturas_{ini:%Y%m%d_%H%M}_{fim:%Y%m%d_%H%M}.xlsx",
        XLSX_MIME,
        type="primary", key="dl_rt", on_click="ignore",
    )


def relatorio_ocorrencias():
    st.subheader("Ocorrências por período")
    st.caption("Alarmes, falhas, mudanças de limite e conexões do ESP32 dentro do intervalo escolhido.")
    ini, fim = escolher_periodo("ro")
    if ini > fim:
        st.warning("A data e hora inicial precisam ser anteriores à final.")
        return

    tipos = mon.banco.consultar("SELECT DISTINCT tipo FROM ocorrencias ORDER BY tipo")["tipo"].tolist()
    escolhidos = st.multiselect("Tipos de ocorrência (vazio = todos)", tipos, key="ro_tipos")

    sql = ("SELECT ts, tipo, detalhe, temperatura, origem FROM ocorrencias WHERE ts BETWEEN ? AND ?")
    params = [ini.isoformat(timespec="seconds"), fim.isoformat(timespec="seconds")]
    if escolhidos:
        sql += " AND tipo IN (" + ",".join("?" * len(escolhidos)) + ")"
        params += escolhidos
    sql += " ORDER BY ts"
    oc = mon.banco.consultar(sql, tuple(params))
    if oc.empty:
        st.info("Nenhuma ocorrência neste período.")
        return
    oc["ts"] = pd.to_datetime(oc["ts"])

    por_tipo = (oc.groupby("tipo")["ts"].agg(["count", "min", "max"]).reset_index()
                .sort_values("count", ascending=False))
    por_tipo.columns = ["Ocorrência", "Quantidade", "Primeira", "Última"]
    detalhe = oc.rename(columns={"ts": "Data e hora", "tipo": "Ocorrência", "detalhe": "Detalhe",
                                 "temperatura": "Temperatura (°C)", "origem": "Origem"})

    st.caption(f"{len(oc)} ocorrências de {ini:%d/%m/%Y %H:%M} até {fim:%d/%m/%Y %H:%M}")
    c1, c2 = st.columns([1, 2])
    c1.dataframe(por_tipo[["Ocorrência", "Quantidade"]], hide_index=True, width="stretch")
    mostrar = detalhe.copy()
    mostrar["Data e hora"] = mostrar["Data e hora"].dt.strftime("%d/%m/%Y %H:%M:%S")
    c2.dataframe(mostrar, hide_index=True, width="stretch")
    if Font is None:
        st.error("O pacote openpyxl não está instalado. Rode: pip install openpyxl")
        return
    st.download_button(
        "Baixar Excel das ocorrências",
        para_excel({"Ocorrências": detalhe, "Resumo por tipo": por_tipo}),
        f"ocorrencias_{ini:%Y%m%d_%H%M}_{fim:%Y%m%d_%H%M}.xlsx",
        XLSX_MIME,
        type="primary", key="dl_ro", on_click="ignore",
    )


def relatorios():
    st.markdown("## Relatórios")
    rel_temp, rel_oc = st.tabs(["Temperaturas", "Ocorrências"])
    with rel_temp:
        relatorio_temperaturas()
    with rel_oc:
        relatorio_ocorrencias()


aba_vivo, aba_relatorios = st.tabs(["Painel ao vivo", "Relatórios"])
with aba_vivo:
    painel()
with aba_relatorios:
    relatorios()
