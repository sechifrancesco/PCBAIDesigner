# SPEC.md — Specifica Tecnica PCB

## 1. Panoramica e Obiettivo
- **Nome progetto:** [es. Sensore Temperatura/Umidità I2C]
- **Versione:** v1.0
- **Scopo:** [Breve descrizione in 2-3 righe di cosa deve fare la scheda]
- **Output richiesti dall'agente:**
  1. Script Python `circuit.py` basato su **SKiDL**.
  2. Netlist KiCad esportata in `./output/[nome_progetto].net`.
  3. Report ERC senza errori bloccanti (`EXIT CODE 0`).

---

## 2. Vincoli di Alimentazione ed Elettrici
Definire sempre tensioni nominali, correnti massime e livelli logici per evitare errori di compatibilità tra integrati.

| Rail / Linea | Tensione Nominale | Corrente Max | Sorgente | Note |
|---|---|---|---|---|
| `VIN_5V` | 5.0 V DC (tol. ±5%) | 500 mA | Connettore `J1` (USB-C / JST) | Ingresso principale |
| `3V3` | 3.3 V DC (tol. ±2%) | 300 mA | Regolatore `U1` (LDO) | Rail logica e sensori |
| `GND` | 0 V | — | Riferimento comune | Piano di massa unico |

- **Livello logico di sistema:** 3.3 V (non usare pin 5V senza traslatore di livello).
- **Protezione ingresso:** [es. Nessuna / Diodo Schottky in serie contro inversione polarità / Fusibile autoripristinante 500 mA].

---

## 3. Architettura a Blocchi e Connessioni
Descrivi ogni blocco funzionale con collegamenti espliciti. Più sei specifico qui, meno probabilità avrà l'agente di inventare connessioni errate.

### Blocco A: Ingresso e Regolazione Alimentazione
- **Connettore ingresso (`J1`):** Pin 1 = `VIN_5V`, Pin 2 = `GND`.
- **Regolatore 3.3V (`U1`):** Tipo `AMS1117-3.3` (o equivalente pin-compatibile).
  - `VI` → `VIN_5V`
  - `VO` → `3V3`
  - `GND` → `GND`
- **Condensatori di disaccoppiamento obbligatori:**
  - `C1`: 10 µF (min. 10V) tra `VIN_5V` e `GND`, vicino a `U1`.
  - `C2`: 100 nF (min. 16V) tra `VIN_5V` e `GND`.
  - `C3`: 10 µF (min. 10V) tra `3V3` e `GND`, vicino a `U1`.
  - `C4`: 100 nF (min. 16V) tra `3V3` e `GND`.

### Blocco B: [Nome blocco principale, es. Microcontrollore / Sensore]
- **Componente principale (`U2`):** [es. `ESP32-WROOM-32` oppure `BME280`]
- **Alimentazione:** collegare tutti i pin `VCC`/`VDD` a `3V3` con un condensatore da `100 nF` dedicato per ogni gruppo di pin di alimentazione.
- **Collegamenti segnale:**
  - `SDA` → `J2` Pin 3 (con resistenza di pull-up `R2` da 4.7 kΩ verso `3V3`)
  - `SCL` → `J2` Pin 4 (con resistenza di pull-up `R3` da 4.7 kΩ verso `3V3`)

### Blocco C: Diagnostica (LED di stato)
- **LED Power (`D1`):** Verde, `Vf` tipica ~2.1 V, corrente target ~5 mA.
- **Resistenza in serie (`R1`):** Calcolata con `(3.3 V - 2.1 V) / 0.005 A = 240 Ω` (usare valore standard E24 più vicino, es. `220 Ω` o `270 Ω`).
- **Collegamento:** `3V3` → `R1` → Anodo `D1` → Catodo `D1` → `GND`.

---

## 4. Librerie KiCad e Convenzioni Footprint
Indicare i nomi standard delle librerie KiCad evita che l'agente generi riferimenti inesistenti.

- **Componenti passivi (R, C, LED):**
  - Package SMD preferito: **`0805`** (facile da saldare a mano e supportato da assembly standard).
  - Librerie simboli SKiDL: `Device` (`R`, `C`, `LED`).
  - Footprint KiCad:
    - Resistenza: `Resistor_SMD:R_0805_2012Metric`
    - Condensatore: `Capacitor_SMD:C_0805_2012Metric`
    - LED: `LED_SMD:LED_0805_2012Metric`
- **Connettori:**
  - Tipo: Pin Header passo 2.54 mm (`Connector_Generic:Conn_01x02` o `Conn_01x04`).
  - Footprint: `Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical`.
- **Regolatore di tensione (`U1`):**
  - Libreria: `Regulator_Linear:AMS1117-3.3`
  - Footprint: `Package_TO_SOT_SMD:SOT-223-3_TabPin2`.

*(Se l'agente non trova esattamente un simbolo o footprint nelle librerie locali, deve cercare il nome esatto via terminale/script anziché inventarlo).*

---

## 5. Vincoli Meccanici e di Produzione (per fase Layout/DRC)
- **Dimensioni massime PCB:** [es. 50 mm × 40 mm]
- **Numero di layer:** 2 (Top + Bottom con piano di massa `GND`).
- **Produttore di riferimento:** [es. JLCPCB / PCBWay]
- **Regole di design minime (Design Rules):**
  - Larghezza minima tracce segnale: `0.20 mm`
  - Larghezza minima tracce alimentazione (`VIN_5V`, `3V3`): `0.50 mm`
  - Clearance minima rame-rame: `0.20 mm`
  - Via minima (foro / pad): `0.30 mm / 0.60 mm`
  - Distanza minima dal bordo (Edge.Cuts): `0.50 mm`
- **Fori di montaggio:** [es. 4× fori M3 agli angoli, non metallizzati, a 3.5 mm dai bordi].

---

## 6. Regole di Validazione e Criteri di Accettazione
L'agente può considerare il task completato **solo** quando tutte le condizioni seguenti sono soddisfatte:

1. Lo script `circuit.py` viene eseguito senza eccezioni (`EXIT CODE 0`).
2. Tutti i componenti istanziati hanno un attributo `footprint` valido e non vuoto.
3. Il controllo `ERC()` di SKiDL non riporta errori bloccanti (eventuali warning su pin `PWR_FLAG` vanno risolti esplicitamente dichiarando `PWR_FLAG` sulle linee `VIN_5V`, `3V3` e `GND`, oppure motivati nel riepilogo finale).
4. Nessun pin di segnale risulta flottante involontariamente (i pin intenzionalmente non usati devono essere collegati a `NC`).
5. I file generati sono salvati in `./output/` e accompagnati da una breve BOM testuale nel messaggio finale (Ref, Valore, Footprint).

---

## 7. Cosa NON fare
- Non modificare o sovrascrivere questo file (`SPEC.md`).
- Non lasciare stringhe placeholder nei footprint o nei valori dei componenti.
- Non ignorare o sopprimere globalmente gli errori ERC per forzare l'uscita con codice 0.