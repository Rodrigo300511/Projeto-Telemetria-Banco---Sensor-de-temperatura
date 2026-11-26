from machine import Pin, PWM, I2C, unique_id
import dht
import time
import sys
import select
import framebuf
import network
import ubinascii

try:
    import config            # WIFI_SSID e WIFI_SENHA; sem ele o monitor roda so local
except ImportError:
    config = None

try:
    from umqtt.simple import MQTTClient
except ImportError:
    MQTTClient = None

LIMITE = 26.0       # a partir daqui dispara o alarme (graus C)
HISTERESE = 0.5      # alarme desliga abaixo de LIMITE - HISTERESE
MEDIA_N = 3
INTERVALO_MS = 2000

PINO_LED = 2
PINO_BUZZER = 19
BUZZER_PASSIVO = True    # False se o buzzer for ativo (tom fixo)
FREQ_BUZZER = 2000       # Hz, so usado no buzzer passivo

PINO_SDA = 21
PINO_SCL = 22

# ---------- Internet (Wi-Fi + MQTT) ----------
BROKER = "broker.hivemq.com"
PORTA_MQTT = 1883
WIFI_RETENTAR_MS = 20000
MQTT_RETENTAR_MS = 15000

ID = ubinascii.hexlify(unique_id()).decode()
CANAL = "monitortemp/" + ID
T_ONLINE = (CANAL + "/online").encode()
T_LINHA = (CANAL + "/linha").encode()
T_COMANDO = (CANAL + "/comando").encode()

mqtt = None                # cliente MQTT; None = sem internet (o alarme segue local)
comandos_rede = []         # comandos que chegaram pelo MQTT, processados no loop
wlan = None
if config is not None and hasattr(config, "WIFI_SSID") and hasattr(config, "WIFI_SENHA"):
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
ultima_wifi = time.ticks_ms() - WIFI_RETENTAR_MS   # tenta na primeira volta
ultima_mqtt = time.ticks_ms() - MQTT_RETENTAR_MS
wifi_estava_ok = False

sensor = dht.DHT11(Pin(4))
led = Pin(PINO_LED, Pin.OUT)
led.off()
buzzer_pin = Pin(PINO_BUZZER, Pin.OUT)
buzzer_pin.off()
_pwm = None

teclado = select.poll()
teclado.register(sys.stdin, select.POLLIN)


# ---------- Display OLED ----------
DISPLAY_TIPO = "SH1106"   # troque para "SSD1306" se for esse o controlador

try:
    i2c = I2C(0, scl=Pin(PINO_SCL), sda=Pin(PINO_SDA), freq=100000)
    if DISPLAY_TIPO == "SH1106":
        import sh1106
        oled = sh1106.SH1106_I2C(128, 64, i2c, addr=0x3C)
    else:
        import ssd1306
        oled = ssd1306.SSD1306_I2C(128, 64, i2c, addr=0x3C)
except Exception as e:
    oled = None
    print("Display nao iniciado (o alarme segue funcionando):", e)

_buf_char = bytearray(8)
_fb_char = framebuf.FrameBuffer(_buf_char, 8, 8, framebuf.MONO_VLSB)


def texto_grande(s, x, y, escala=3):
    """Escreve texto ampliado (fonte 8x8 vezes 'escala')."""
    for c in s:
        _fb_char.fill(0)
        _fb_char.text(c, 0, 0, 1)
        for py in range(8):
            for px in range(8):
                if _fb_char.pixel(px, py):
                    oled.fill_rect(x + px * escala, y + py * escala, escala, escala, 1)
        x += 8 * escala


def centro(s, largura_char=8):
    return max(0, (128 - len(s) * largura_char) // 2)


def tela_mensagem(linha1, linha2=""):
    if oled is None:
        return
    oled.fill(0)
    oled.text(linha1, centro(linha1), 20)
    if linha2:
        oled.text(linha2, centro(linha2), 36)
    oled.show()


def tela_leitura(temp, media, umid):
    if oled is None:
        return
    oled.fill(0)
    titulo = "!! ALARME !!" if alarme else "Temperatura"
    oled.text(titulo, centro(titulo), 0)
    if mqtt is not None:
        oled.text("W", 120, 0)       # online pela internet
    t ="{:.1f}C".format(temp)
    texto_grande(t, centro(t, 24), 14)
    oled.text("Media: {:.1f} C".format(media), 0, 44)
    oled.text("Umid:{:.0f}% Bz:{}".format(umid, "MUDO" if buzzer_mudo else "ON"), 0, 56)
    oled.show()


def tela_invertida_on():
    if oled is not None:
        oled.invert(1)


def tela_invertida_off():
    if oled is not None:
        oled.invert(0)


# ---------- Buzzer ----------
def buzzer_on(freq=FREQ_BUZZER):
    global _pwm
    if BUZZER_PASSIVO:
        if _pwm is None:
            _pwm = PWM(Pin(PINO_BUZZER))
            _pwm.freq(freq)
            try:
                _pwm.duty_u16(32768)   # firmwares novos
            except AttributeError:
                _pwm.duty(512)         # firmwares antigos
        else:
            _pwm.freq(freq)
    else:
        buzzer_pin.on()


def buzzer_off():
    global _pwm
    if BUZZER_PASSIVO:
        if _pwm is not None:
            _pwm.deinit()
            _pwm = None
            Pin(PINO_BUZZER, Pin.OUT).off()
    else:
        buzzer_pin.off()


# ---------- Pisca nao-bloqueante (cada saida no seu ritmo) ----------
class Pisca:
    def __init__(self, ligar, desligar, on_ms, off_ms):
        self.ligar = ligar
        self.desligar = desligar
        self.on_ms = on_ms
        self.off_ms = off_ms
        self.ativo = False
        self.estado = False
        self.t = time.ticks_ms()

    def iniciar(self):
        if not self.ativo:
            self.ativo = True
            self.estado = False
            self.t = time.ticks_ms() - self.off_ms  # liga na hora

    def parar(self):
        self.ativo = False
        self.estado = False
        self.desligar()

    def atualizar(self):
        if not self.ativo:
            return
        agora = time.ticks_ms()
        dur = self.on_ms if self.estado else self.off_ms
        if time.ticks_diff(agora, self.t) >= dur:
            self.t = agora
            self.estado = not self.estado
            if self.estado:
                self.ligar()
            else:
                self.desligar()


# ---------- Sequencia de alarme do buzzer (nao-bloqueante) ----------
class Sequencia:
    def __init__(self, passos):
        self.passos = passos   # lista de (ligado, duracao_ms, freq)
        self.ativo = False
        self.i = 0
        self.t = time.ticks_ms()

    def _aplicar(self):
        ligado, _, freq = self.passos[self.i]
        if ligado:
            buzzer_on(freq)
        else:
            buzzer_off()

    def iniciar(self):
        if not self.ativo:
            self.ativo = True
            self.i = 0
            self.t = time.ticks_ms()
            self._aplicar()

    def parar(self):
        self.ativo = False
        buzzer_off()

    def atualizar(self):
        if not self.ativo:
            return
        agora = time.ticks_ms()
        if time.ticks_diff(agora, self.t) >= self.passos[self.i][1]:
            self.t = agora
            self.i = (self.i + 1) % len(self.passos)
            self._aplicar()


# Bips longos com pausas curtas: quase continuo.
# No buzzer passivo alterna grave (1120 Hz) / agudo (2800 Hz) - efeito sirene.
PADRAO_ALARME = [
    (True, 600, 1120), (False, 100, 0),
    (True, 600, 2800), (False, 100, 0),
]

pisca_led = Pisca(led.on, led.off, 150, 150)                          # pisca rapido
pisca_buzzer = Sequencia(PADRAO_ALARME)
pisca_tela = Pisca(tela_invertida_on, tela_invertida_off, 500, 500)   # tela pisca invertendo
buzzer_mudo = False


def bip_inicial():
    led.on()
    buzzer_on()
    time.sleep_ms(80)
    led.off()
    buzzer_off()


def ler_dht11(tentativas=3):
    for _ in range(tentativas):
        try:
            sensor.measure()
            b = sensor.buf
            temp = b[2] + (b[3] & 0x7F) / 10
            if b[3] & 0x80:
                temp = -temp
            umid = b[0] + b[1] / 10
            if 0 <= temp <= 50 and 5 <= umid <= 95:
                return temp, umid
        except OSError:
            pass
        time.sleep_ms(1100)
    return None, None


historico = []
alarme = False
ultima_leitura = time.ticks_ms() - INTERVALO_MS
ultimos = None          # (temp, media, umid) para redesenhar a tela
rodando = True
comando = ""            # texto digitado/enviado ate o Enter


# ---------- Rede ----------
def derrubar_mqtt():
    """Descarta o cliente MQTT; o loop reconecta depois, sem parar o alarme."""
    global mqtt
    c, mqtt = mqtt, None
    if c is not None:
        try:
            c.sock.close()
        except Exception:
            pass


def ao_receber(topico, msg):
    try:
        comandos_rede.append(msg.decode())    # so guarda; o loop principal executa
    except Exception:
        pass


def conectar_mqtt():
    global mqtt
    c = None
    try:
        c = MQTTClient("esp32-" + ID, BROKER, port=PORTA_MQTT, keepalive=60)
        c.set_last_will(T_ONLINE, b"0", retain=True)
        c.set_callback(ao_receber)
        c.connect()
        c.subscribe(T_COMANDO)
        c.publish(T_ONLINE, b"1", retain=True)
        mqtt = c
        print("Online pela internet. Canal:", CANAL)
    except Exception as e:
        mqtt = None
        if c is not None:
            try:
                c.sock.close()
            except Exception:
                pass
        print("MQTT nao conectou (tento de novo em 15 s):", e)


def gerenciar_rede():
    """Chamada a cada volta do loop; nunca espera a conexao terminar."""
    global ultima_wifi, ultima_mqtt, wifi_estava_ok
    if wlan is None:
        return
    agora = time.ticks_ms()
    if not wlan.isconnected():
        if wifi_estava_ok:
            wifi_estava_ok = False
            print("Wi-Fi caiu.")
        derrubar_mqtt()
        if time.ticks_diff(agora, ultima_wifi) >= WIFI_RETENTAR_MS:
            ultima_wifi = agora
            try:
                try:
                    wlan.disconnect()    # cancela tentativa anterior pendurada
                except OSError:
                    pass
                wlan.connect(config.WIFI_SSID, config.WIFI_SENHA)
                print("Conectando ao Wi-Fi '{}'...".format(config.WIFI_SSID))
            except OSError as e:
                print("Wi-Fi falhou:", e)
        return
    if not wifi_estava_ok:
        wifi_estava_ok = True
        print("Wi-Fi conectado, IP:", wlan.ifconfig()[0])
    if mqtt is None and MQTTClient is not None \
            and time.ticks_diff(agora, ultima_mqtt) >= MQTT_RETENTAR_MS:
        ultima_mqtt = agora
        conectar_mqtt()


def log(linha):
    """Imprime na USB e, se estiver online, publica a mesma linha no MQTT."""
    print(linha)
    if mqtt is not None:
        try:
            mqtt.publish(T_LINHA, linha)
        except Exception:
            derrubar_mqtt()


# ---------- Comandos (USB e MQTT usam a mesma funcao) ----------
#   q        -> parar
#   m        -> mutar/desmutar buzzer
#   L27.5    -> muda o limite do alarme para 27.5 C
def executar(cmd):
    global LIMITE, buzzer_mudo, rodando
    cmd = cmd.strip()
    if cmd in ("q", "Q"):
        rodando = False
    elif cmd in ("m", "M"):
        buzzer_mudo = not buzzer_mudo
        if buzzer_mudo:
            pisca_buzzer.parar()
            log("Buzzer mudo (LED e tela continuam avisando)")
        else:
            log("Buzzer reativado")
            if alarme:
                pisca_buzzer.iniciar()
        if ultimos:
            tela_leitura(*ultimos)
    elif cmd[:1] in ("L", "l"):
        try:
            novo = float(cmd[1:])
            if 0 <= novo <= 50:
                LIMITE = novo
                log("OK LIMITE {:.1f}".format(LIMITE))
            else:
                log("ERRO LIMITE fora da faixa (0 a 50)")
        except ValueError:
            log("ERRO LIMITE invalido")

print("Alarme a partir de {:.1f} C (LED GPIO{} + buzzer GPIO{})".format(
    LIMITE, PINO_LED, PINO_BUZZER))
print("Comandos (+ Enter): q = parar | m = mutar buzzer | L27.5 = novo limite")
print("Canal MQTT:", CANAL)
if wlan is None:
    print("Sem config.py com WIFI_SSID/WIFI_SENHA: rodando so local, sem internet.")
elif MQTTClient is None:
    print("umqtt.simple nao encontrado em /lib: rodando so local, sem internet.")
tela_mensagem("Iniciando...", "Limite {:.1f} C".format(LIMITE))
bip_inicial()

try:
    while rodando:
        gerenciar_rede()
        if mqtt is not None:
            try:
                mqtt.check_msg()
            except Exception:
                derrubar_mqtt()
        while comandos_rede:
            executar(comandos_rede.pop(0))

        if time.ticks_diff(time.ticks_ms(), ultima_leitura) >= INTERVALO_MS:
            ultima_leitura = time.ticks_ms()
            temp, umid = ler_dht11()

            if temp is None:
                log("Falha na leitura (3 tentativas). Confira a ligacao.")
                tela_mensagem("Falha na leitura", "Confira o DHT11")
            else:
                historico.append(temp)
                if len(historico) > MEDIA_N:
                    historico.pop(0)
                media = sum(historico) / len(historico)

                if not alarme and media >= LIMITE:
                    alarme = True
                    log(">>> ALERTA: temperatura chegou em {:.1f} C".format(media))
                    pisca_led.iniciar()
                    pisca_tela.iniciar()
                    if not buzzer_mudo:
                        pisca_buzzer.iniciar()
                elif alarme and media < LIMITE - HISTERESE:
                    alarme = False
                    log(">>> Temperatura normalizada")
                    pisca_led.parar()
                    pisca_buzzer.parar()
                    pisca_tela.parar()

                ultimos = (temp, media, umid)
                tela_leitura(temp, media, umid)

                log("Atual: {:.1f} C | Media: {:.1f} C | Umidade: {:.0f} % | "
                    "Alarme: {} | Buzzer: {} | Limite: {:.1f}".format(
                        temp, media, umid,
                        "ATIVO" if alarme else "desligado",
                        "mudo" if buzzer_mudo else "ligado",
                        LIMITE))

        # LED, buzzer e tela atualizam sozinhos, cada um no seu ritmo
        pisca_led.atualizar()
        pisca_buzzer.atualizar()
        pisca_tela.atualizar()

        # Comandos por linha (Thonny ou painel Streamlit):
        #   q        -> parar
        #   m        -> mutar/desmutar buzzer
        #   L27.5    -> muda o limite do alarme para 27.5 C
        if teclado.poll(10):
            c = sys.stdin.read(1)
            if c not in ("\r", "\n"):
                if len(comando) < 20:
                    comando += c
                continue
            cmd = comando.strip()
            comando = ""
            executar(cmd)
finally:
    pisca_led.parar()
    pisca_buzzer.parar()
    pisca_tela.parar()
    tela_mensagem("Parado")
    if mqtt is not None:
        try:
            mqtt.publish(T_ONLINE, b"0", retain=True)
            mqtt.disconnect()
        except Exception:
            pass
        mqtt = None
    print("Parado. LED, buzzer e tela desligados.")
