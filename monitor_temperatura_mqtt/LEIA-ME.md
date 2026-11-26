# Monitor de temperatura online (ESP32 + DHT11 + painel Streamlit)

O ESP32 mede temperatura e umidade, avisa localmente (LED, buzzer e display) quando passa do limite e
publica tudo pela internet. O painel Streamlit recebe essas leituras, guarda em SQLite, mostra gráficos,
deixa mudar o limite do alarme e gera relatórios em Excel (.xlsx).

```
ESP32 (MicroPython) --Wi-Fi/MQTT--> broker.hivemq.com <--MQTT-- painel Streamlit (app.py) --> SQLite --> Excel
 DHT11 + LED + buzzer + OLED         canal monitortemp/<ID>      gráficos, limite, relatórios
```

O alarme da placa continua funcionando sem Wi-Fi. A internet só acrescenta o painel.

## Arquivos

| Arquivo | Onde roda | O que faz |
|---|---|---|
| `main.py` | No ESP32 | Lê o sensor, controla alarme/display, conecta ao Wi-Fi e ao MQTT |
| `config.py` | No ESP32 (não está nesta pasta) | `WIFI_SSID` e `WIFI_SENHA` da rede 2,4 GHz |
| `app.py` | No computador | Painel Streamlit (internet, USB ou demonstração) |
| `requirements.txt` | No computador | Dependências do painel |
| `monitor_temperatura.db` | No computador | Banco SQLite criado pelo painel |
| `.streamlit/config.toml` | No computador | Cores do painel |

## 1. Hardware

Componentes: ESP32 DevKit (ponte USB CP210x), sensor DHT11, display OLED 128x64 com controlador SH1106
(I2C), buzzer passivo e o LED da própria placa.

| Componente | Pino do componente | Pino do ESP32 |
|---|---|---|
| DHT11 | DATA | GPIO 4 |
| DHT11 | VCC / GND | 3V3 / GND |
| Buzzer passivo | + | GPIO 19 (PWM) |
| Buzzer passivo | – | GND |
| Display OLED SH1106 | SDA | GPIO 21 |
| Display OLED SH1106 | SCL | GPIO 22 |
| Display OLED SH1106 | VCC / GND | 3V3 / GND |
| LED | (LED da placa) | GPIO 2 |

Observações:

- O display usa o endereço I2C `0x3C`. Se o seu for SSD1306, troque `DISPLAY_TIPO` no `main.py`.
- Se o buzzer for ativo (tom fixo), troque `BUZZER_PASSIVO = False` no `main.py`.
- Se o DHT11 for o sensor solto (sem módulo), ele precisa de um resistor de 10 kΩ entre DATA e VCC.
- O ESP32 só conecta em Wi-Fi de 2,4 GHz.

## 2. Software da placa (Thonny)

1. Instale o MicroPython no ESP32 e abra o Thonny com o interpretador "MicroPython (ESP32)".
2. Confirme que estas bibliotecas existem na placa (pasta `/lib`): `sh1106.py` (ou `ssd1306.py`) e
   `umqtt/simple.py`. Para o MQTT, com a placa no Wi-Fi: `import mip; mip.install("umqtt.simple")`.
3. Crie o `config.py` na placa:

   ```python
   WIFI_SSID = "nome_da_rede"
   WIFI_SENHA = "senha_da_rede"
   ```

4. Abra o `main.py` deste projeto e use Arquivo > Salvar como > dispositivo MicroPython, com o nome
   `main.py`. Com esse nome ele roda sozinho quando a placa liga.
5. No terminal do Thonny devem aparecer, nesta ordem:

   ```
   Canal MQTT: monitortemp/<ID da placa>
   Conectando ao Wi-Fi...
   Wi-Fi conectado, IP: ...
   Online pela internet. Canal: monitortemp/<ID da placa>
   ```

   O canal da placa de exemplo é `monitortemp/SEU_ID_DA_PLACA`. Quando a placa está online, aparece um **W**
   no canto do display.

Sem `config.py` (ou sem Wi-Fi) a placa roda só local, sem erro.

### Alarme

- A cada 2 s lê o DHT11 e calcula a média das 3 últimas leituras.
- A média passou do limite (padrão 26,0 °C): LED pisca, buzzer toca (sirene grave/agudo) e a tela pisca invertida.
- O alarme só desliga quando a média cai 0,5 °C abaixo do limite (histerese).
- Comandos aceitos pela USB (Thonny, digitar e Enter) **e** pela internet: `q` parar, `m` mutar/reativar
  o buzzer, `L27.5` novo limite (0 a 50 °C).

### Tópicos MQTT

| Tópico | Quem publica | Conteúdo |
|---|---|---|
| `monitortemp/<ID>/linha` | ESP32 | A mesma linha de texto que sai pela USB (leitura, alertas, confirmações) |
| `monitortemp/<ID>/online` | ESP32 | `1` online, `0` offline (retido; o broker publica `0` se a placa cair) |
| `monitortemp/<ID>/comando` | Painel | `m`, `L27.5`, `q` |

## 3. Painel Streamlit

```powershell
cd monitor_temperatura
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m streamlit run app.py
```

Abre em http://localhost:8501. Para ativar o ambiente no terminal: `.\.venv\Scripts\Activate.ps1`.

### Barra lateral

- **Origem dos dados:** *ESP32 pela internet (Wi-Fi)*, *ESP32 pela USB* ou *Demonstração (sem placa)*.
- **Internet:** campo "Canal do ESP32" (fica salvo no banco) e botões Conectar / Desconectar.
- **USB:** escolhe a porta COM. Feche o Thonny antes, só um programa usa a porta por vez.
- **Demonstração:** gera leituras simuladas, bom para testar sem a placa.
- **Limite do alarme:** envia o novo limite à placa; a confirmação aparece em Ocorrências.
- **Buzzer:** silencia ou reativa.
- **Dados salvos:** apaga todo o histórico (pede confirmação). Apague os dados de demonstração antes de usar de verdade.

### Aba "Painel ao vivo"

- **Cabeçalho:** estado da conexão. Pela internet: *Conectando ao servidor...* (cinza), *Aguardando o ESP32
  aparecer na internet*, *ESP32 online pela internet* (azul-petróleo) ou *ESP32 offline: confira o Wi-Fi
  da placa* (vermelho).
- **Leitura atual:** temperatura grande, situação (*Temperatura normal* ou *Alarme ativo*, em vermelho) e
  uma escala de 15 a 40 °C com a marca do limite.
- **Indicadores:** média das últimas 3, umidade, estado do buzzer e hora da última leitura. Se passar de
  10 s sem leitura, aparece o aviso "Confira se o ESP32 está ligado e conectado."
- **Histórico:** gráfico de 15 min, 1 h, 6 h ou 24 h, com a linha do limite e pontos vermelhos nos
  momentos de alarme.
- **Ocorrências:** alarmes, normalizações, falhas de leitura, mudanças de limite, buzzer e conexões.
- **Leituras salvas:** as últimas 500 leituras. As duas tabelas têm botão **Baixar (Excel)**.

### Aba "Relatórios" (Excel .xlsx)

Os dois relatórios têm filtro de **data e hora inicial e final**.

- **Temperaturas:**
  - *Agrupado por intervalo* (1, 5, 15, 30 min, 1 h ou 1 dia) com as métricas que o cliente marcar:
    média, mínima, máxima e mediana. Opcionais: umidade média e quantidade de leituras com alarme.
  - *Todas as leituras*: uma linha por leitura.
  - O arquivo tem a aba **Temperaturas** e a aba **Resumo** (período, total de leituras, mínima, máxima e
    média gerais, alarmes, data de geração).
- **Ocorrências:** filtro opcional por tipo; mostra a contagem por tipo e o detalhe. O arquivo tem a aba
  **Ocorrências** e a aba **Resumo por tipo** (quantidade, primeira e última).

## 4. Banco de dados (SQLite)

O arquivo `monitor_temperatura.db` é criado ao lado do `app.py`. Tabelas:

| Tabela | Colunas |
|---|---|
| `leituras` | `ts`, `atual`, `media`, `umidade`, `alarme`, `buzzer`, `limite`, `origem` (`internet`, `esp32` ou `demo`) |
| `ocorrencias` | `ts`, `tipo`, `detalhe`, `temperatura`, `origem` |
| `config` | `chave`, `valor` (limite escolhido e canal) |

O histórico fica salvo mesmo fechando o painel. Para guardar uma cópia, copie o arquivo `.db`.

## Problemas comuns

| Sintoma | O que fazer |
|---|---|
| Painel fica em "Aguardando o ESP32 aparecer na internet" | Confira se a placa está ligada, no Wi-Fi 2,4 GHz e se o canal digitado é o mesmo impresso no Thonny |
| Placa não passa de "Conectando ao Wi-Fi..." | Confira `WIFI_SSID` e `WIFI_SENHA` no `config.py` da placa |
| "MQTT nao conectou" | Sem internet na rede ou broker fora do ar; a placa tenta de novo a cada 15 s |
| Porta USB "em uso" | Feche o Thonny, ou use a origem pela internet |
| Display apagado | Confira SDA 21 / SCL 22 e o tipo (`SH1106` ou `SSD1306`) |
| Sem botão de Excel / erro de openpyxl | `pip install openpyxl` no ambiente do painel |

## Cuidados

- O broker `broker.hivemq.com` é público e sem senha: quem souber o canal pode ler as leituras e enviar
  comandos. Serve para demonstração; para uso real, use um broker privado com usuário e senha.
- Enquanto a placa conecta ao broker, o alarme pode pausar por alguns segundos se a rede estiver ruim.
