"""
Codigos de pagamento FEBRABAN — codigo de barras, linha digitavel e o que se deriva deles.

Modulo SEM DEPENDENCIAS (so stdlib) de proposito: o caminho do CORPO do e-mail precisa
apenas normalizar/validar digitos, e antes importava o `extract_pdf` inteiro para isso —
carregando pandas, pdfplumber, PIL e pypdf (~580 ms) so para rodar alguns regex. Era esse
peso que obrigava o import lazy com fallback silencioso em `read_emails`.

O `extract_pdf` reexporta tudo o que esta aqui, entao quem ja importava de la continua
funcionando.
"""

import re
from datetime import date, datetime, timedelta, timezone


def normalize_barcode(raw):
    """Normaliza E VALIDA — a escolha SEGURA, de proposito com o nome mais curto.

    Rejeita o codigo que o DV REFUTA (ver `barcode_dv_refuted`). Use esta em qualquer
    captura cuja procedencia voce nao possa garantir: e o comportamento correto quando os
    digitos podem ter sido COLADOS por uma janela de regex, caso em que o "codigo" nao e
    codigo de nada e envenenaria a dedup.

    Para os digitos vindos de uma captura ESTRUTURADA (5 campos FEBRABAN validados) ou de
    um extrator de documento (Vision/LLM), use `normalize_barcode_allow_misread` — la um
    DV que nao fecha e leitura corrompida de um codigo REAL, e apaga-lo perderia a unica
    chave de dedup do titulo.

    O padrao e o SEGURO porque as duas falhas nao se equivalem: codigo inventado causa
    dedup falsa e PERDA SILENCIOSA de pagavel; barcode ausente so custa a chave de dedup,
    com a conta gravada do mesmo jeito."""
    barcode = _normalize_barcode_format(raw)
    return None if barcode_dv_refuted(barcode) else barcode


def normalize_barcode_allow_misread(raw):
    """Normaliza SEM julgar o DV — para digitos de procedencia CONFIAVEL (captura
    estruturada ou extrator de documento), em que um DV que nao fecha significa OCR lendo
    errado um codigo REAL. Ver `normalize_barcode` para o porque da assimetria."""
    return _normalize_barcode_format(raw)


def _normalize_barcode_format(raw):
    """Normalizacao pura (sem politica de confianca): so digitos + comprimento valido.

    Aceita os formatos de codigo de pagamento brasileiros (com ou sem mascara —
    pontos, espacos e hifens sao removidos):
    - 44 digitos: codigo de barras OU chave de acesso (NF-e/CT-e) — retorna como esta
    - 47 digitos: linha digitavel bancaria FEBRABAN -> converte para barcode 44
    - 48 digitos: linha digitavel de arrecadacao (concessionaria/tributo) -> mantem
    - Outros comprimentos ou None: retorna None
    """
    if not raw:
        return None
    digits = re.sub(r"\D", "", str(raw))
    if len(digits) == 44:
        return digits
    if len(digits) == 48:
        # Arrecadacao (agua/luz/tributo): 4 blocos de 11+1 DV. Mantida na forma
        # de linha digitavel — e um codigo de pagamento valido por si so.
        #
        # INVARIANTE: toda arrecadacao FEBRABAN comeca por '8' (identificador de
        # produto). O filtro existe porque as capturas FROUXAS de codigo de barras
        # (regex de janela, que atravessa quebra de linha) podem COLAR digitos de
        # trechos diferentes e formar 48 digitos — comprimento aceito aqui, gerando um
        # codigo INVENTADO que envenena a dedup por barcode. Verificado contra os dados
        # reais: 35/35 dos barcodes de 48 digitos gravados comecam por '8'.
        return digits if digits.startswith("8") else None
    if len(digits) == 47:
        # Linha de ARRECADACAO (48) com um digito a menos: '8' + id_valor 6-9 na 3a posicao. A
        # conversao bancaria abaixo a embaralharia num "boleto" de 44 inventado.
        if digits[0] == "8" and digits[2] in _ARRECADACAO_ID_VALOR:
            return None
        # Estrutura linha digitavel: banco(3)+moeda(1)+cl1(5)+dv1+cl2(10)+dv2+cl3(10)+dv3+dg(1)+venc(4)+valor(10)
        return (
            digits[0:4]   +   # banco + moeda
            digits[32:33] +   # digito verificador geral
            digits[33:47] +   # vencimento (4) + valor (10)
            digits[4:9]   +   # campo livre 1 (5 digitos, sem DV)
            digits[10:20] +   # campo livre 2 (10 digitos, sem DV)
            digits[21:31]     # campo livre 3 (10 digitos, sem DV)
        )
    return None


def barcode_dv_refuted(barcode) -> bool:
    """O DV REFUTA este codigo? (True = comprovadamente errado.)

    O nome afirma o que a funcao consegue PROVAR. Uma versao "is_valid" seria lida como
    "foi validado" e mentiria nos casos em que a regra nem se aplica — aqui, False
    significa apenas NAO REFUTADO (DV confere OU nao ha DV a conferir), nunca "valido".

    Layout: banco(3) moeda(1) DV(1) fator(4) valor(10) campo_livre(25). O DV e modulo 11
    sobre os 43 digitos restantes, pesos 2..9 ciclicos da DIREITA para a esquerda; resto
    0, 10 ou 11 => DV 1.

    Retorna False quando a regra NAO SE APLICA (chave de acesso NF-e/CT-e, arrecadacao de
    48, comprimento invalido, None): nao ha o que refutar.

    Medido contra os dados reais: `pdf_text` 228/228 e `email_body` 6/6 conferem — ou
    seja, digito extraido do TEXTO sempre fecha. `pdf_vision` fecha em 36/56: o DV e um
    discriminador preciso de leitura corrompida por OCR (o id 463, ja documentado como
    barcode corrompido, esta entre as falhas)."""
    if not is_boleto_barcode(barcode):
        return False
    digits = re.sub(r"\D", "", str(barcode))
    if len(digits) != 44:              # arrecadacao (48) tem outro esquema de DV
        return False
    corpo = digits[:4] + digits[5:]    # tudo menos o proprio DV (posicao 4)
    soma, peso = 0, 2
    for ch in reversed(corpo):
        soma += int(ch) * peso
        peso = 2 if peso == 9 else peso + 1
    dv = 11 - (soma % 11)
    return (1 if dv in (0, 10, 11) else dv) != int(digits[4])


# Campos da linha digitavel de 47: (inicio, fim) do conteudo; o DV modulo 10 vem logo depois.
_LINE_FIELDS = ((0, 9), (10, 20), (21, 31))


def _field_check_digit(field: str) -> int:
    """DV modulo 10 de um campo da linha digitavel: pesos 2,1 da direita, somando os algarismos."""
    total = sum(sum(divmod(int(ch) * (2 - i % 2), 10)) for i, ch in enumerate(reversed(field)))
    return (10 - total % 10) % 10


def barcode_from_printed_line(raw) -> "str | None":
    """Codigo de 44 a partir da linha digitavel bancaria de 47 COMPLETAMENTE conferida, ou None.

    Prova exigida de quem ADOTA um codigo relido no lugar de um descartado: 47 digitos, os TRES
    DVs de campo (cobrem o campo livre, que o DV geral so cobre em conjunto) e o DV geral.
    Nunca aceita a forma de 44: ali a conversao do modelo nao deixa o que conferir. Funcao pura."""
    d = re.sub(r"\D", "", str(raw or ""))
    if len(d) != 47:
        return None
    if any(_field_check_digit(d[a:b]) != int(d[b]) for a, b in _LINE_FIELDS):
        return None
    code = _normalize_barcode_format(d)
    if code is None or not is_boleto_barcode(code) or barcode_dv_refuted(code):
        return None
    return code


# ── Arrecadacao (guia de tributo / concessionaria) ────────────────────────────
# Layout do CODIGO DE BARRAS de arrecadacao (44 digitos, sem os DVs de bloco):
#     produto(1)='8' segmento(1) id_valor(1) DV_geral(1) valor(11) empresa(4) campo_livre(25)
# A LINHA DIGITAVEL (48) e o mesmo conteudo em 4 blocos de 12 = 11 digitos + DV do bloco.
#
# O `id_valor` (posicao 3) diz o que o campo de 11 digitos SIGNIFICA e como o DV geral e
# calculado — os dois de uma vez, e por isso ele e a chave de tudo aqui:
#     6 = valor EFETIVO   (DV modulo 10)     8 = valor EFETIVO   (DV modulo 11)
#     7 = valor REFERENCIA (DV modulo 10)    9 = valor REFERENCIA (DV modulo 11)
# "Referencia" NAO e dinheiro — e um identificador (contrato, matricula, competencia).
# Tratar 7/9 como valor gravaria um numero enorme e arbitrario como se fosse R$.
_ARRECADACAO_VALOR_EFETIVO = ("6", "8")
_ARRECADACAO_MOD11 = ("8", "9")
_ARRECADACAO_ID_VALOR = ("6", "7", "8", "9")


def arrecadacao_44(barcode) -> "str | None":
    """Codigo de barras de arrecadacao com 44 digitos, a partir de 44 ou 48 (linha digitavel).

    Da linha digitavel de 48, descarta o DV de cada um dos 4 blocos de 12. Retorna None
    para qualquer coisa que nao seja arrecadacao (nao comeca por '8', outro comprimento)."""
    if not barcode:
        return None
    d = re.sub(r"\D", "", str(barcode))
    if not d.startswith("8"):
        return None                     # invariante do produto '8' (mesma de is_boleto_barcode)
    if len(d) == 44:
        return d
    if len(d) == 48:
        return d[0:11] + d[12:23] + d[24:35] + d[36:47]
    return None


def arrecadacao_dv_refuted(barcode) -> bool:
    """O DV GERAL refuta este codigo de arrecadacao? (True = comprovadamente errado.)

    Contraparte de `barcode_dv_refuted` para o esquema de arrecadacao, que aquela funcao
    declara nao cobrir ("arrecadacao (48) tem outro esquema de DV"). Mesma semantica de
    nome: False significa NAO REFUTADO (confere OU a regra nao se aplica), nunca "valido".

    O modulo vem do `id_valor`: 6/7 -> modulo 10; 8/9 -> modulo 11. Existe para que o
    valor embutido so seja adotado quando o codigo foi lido corretamente — sem isso, um
    barcode corrompido por OCR sobrescreveria um valor que o LLM leu certo (a mesma classe
    de falha do id 463, em que o fator de um barcode mal lido estragou o vencimento)."""
    d = arrecadacao_44(barcode)
    if d is None or d[2] not in ("6", "7", "8", "9"):
        return False                    # nao ha o que refutar
    corpo = d[:3] + d[4:]               # tudo menos o proprio DV (posicao 4)
    return _arrecadacao_check_digit(corpo, d[2] in _ARRECADACAO_MOD11) != int(d[3])


def _arrecadacao_check_digit(corpo: str, mod11: bool) -> int:
    """DV de arrecadacao (modulo 10 ou 11) — o mesmo calculo do DV geral e do de cada bloco."""
    if mod11:
        soma, peso = 0, 2
        for ch in reversed(corpo):
            soma += int(ch) * peso
            peso = 2 if peso == 9 else peso + 1
        resto = soma % 11
        return 0 if resto in (0, 1) else 11 - resto
    soma, peso = 0, 2
    for ch in reversed(corpo):
        prod = int(ch) * peso
        soma += prod if prod < 10 else prod - 9
        peso = 1 if peso == 2 else 2
    return (10 - soma % 10) % 10


def arrecadacao_line_is_consistent(line) -> bool:
    """Linha digitavel de 48 com os QUATRO DVs de bloco e o DV geral conferindo.

    Prova forte, exigida de quem procura a linha em posicoes alternativas de um texto numerico:
    sem ela, uma tabela de valores produz pagavel falso."""
    d = re.sub(r"\D", "", str(line or ""))
    if len(d) != 48 or d[0] != "8" or d[2] not in ("6", "7", "8", "9"):
        return False
    mod11 = d[2] in _ARRECADACAO_MOD11
    blocos = (d[i:i + 12] for i in range(0, 48, 12))
    return (all(_arrecadacao_check_digit(b[:11], mod11) == int(b[11]) for b in blocos)
            and not arrecadacao_dv_refuted(d))


def amount_from_arrecadacao(barcode) -> "float | None":
    """Valor (R$) embutido no codigo de barras de ARRECADACAO — posicoes 5-15, em centavos.

    E o TOTAL A RECOLHER: o emissor codifica o valor que sera efetivamente debitado, ja
    com atualizacao monetaria, juros e multa. Numa GNRE isso o distingue do "Valor
    Principal" impresso ao lado, que e so a parcela do tributo — e era o que o LLM vinha
    copiando (27 das 31 guias gravadas A MENOR, R$ 297,17 no total).

    Retorna None quando o valor nao e confiavel, e cada motivo importa:
      - `id_valor` 7/9 => o campo e valor de REFERENCIA (identificador), nao dinheiro;
      - DV geral refutado => o codigo foi lido errado (OCR), entao o valor tambem esta;
      - fora da faixa plausivel => lixo.
    Determinístico e imune ao LLM, como o fator de vencimento e para o vencimento."""
    d = arrecadacao_44(barcode)
    if d is None or d[2] not in _ARRECADACAO_VALOR_EFETIVO:
        return None
    if arrecadacao_dv_refuted(barcode):
        return None
    try:
        valor = int(d[4:15]) / 100.0
    except ValueError:
        return None
    return valor if 0 < valor < 5_000_000 else None


# Razao a partir da qual o total embutido deixa de ser "juros" e passa a ser DESLOCAMENTO DE
# DIGITO do OCR. 10 e a assinatura MEDIDA da corrupcao (ver `barcode_self_refuted`: "valor
# exatamente 10x o do documento"), e esta muito acima de qualquer acrescimo real — atingi-la
# por juros exigiria 900% sobre o principal.
_ARRECADACAO_OCR_SHIFT_RATIO = 10.0


def arrecadacao_value_refuted(barcode, amount) -> bool:
    """O valor embutido na arrecadacao se REFUTA contra o do documento? (True = corrompido.)

    Contraparte de `barcode_self_refuted` para o esquema de arrecadacao, e com a MESMA
    semantica de nome: False significa NAO REFUTADO (confere OU a regra nao se aplica),
    nunca "valido". Existe so para os caminhos VISUAIS, em que o proprio codigo e OCR: ali
    `apply_arrecadacao_amount` SOBRESCREVE o valor lido do documento, e um deslocamento de
    digito gravaria 10x a divida.

    Por que so UMA direcao (barcode MAIOR que o documento):
      - a assinatura medida do OCR e o valor 10x MAIOR (mesmo sinal do id 463);
      - refutar o lado oposto (barcode 10x MENOR) faria a guarda BLOQUEAR a correcao e
        manter o numero do LLM, gravando A MENOR — que e exatamente o estrago que a regra
        da guia existe para matar (27 das 31 GNRE a menor, R$ 297,17).
    Um total legitimo nunca chega a 10x o principal: seriam 900% de juros. Casos reais
    ficam em 1,01x (id 773) e 1,19x (id 817).

    Retorna False quando nao ha o que refutar: nao e arrecadacao, sem valor embutido
    confiavel (o DV ja barrou), ou sem `amount` positivo do documento para comparar."""
    bc_amount = amount_from_arrecadacao(barcode)
    if bc_amount is None:
        return False
    if amount in (None, ""):
        return False                    # nada com que cruzar
    try:
        doc_amount = float(amount)
    except (TypeError, ValueError):
        return False                    # amount ilegivel: nao e prova de erro do codigo
    if doc_amount <= 0:
        return False                    # documento sem valor: o barcode e a unica fonte
    return bc_amount / doc_amount >= _ARRECADACAO_OCR_SHIFT_RATIO


# ── Guia municipal de Sao Paulo (DAMSP) ──────────────────────────────────────
# Convenio 5701 (segmento 1 = prefeitura): o campo livre COMECA pela validade da guia em AAMMDD.
# Regra OBSERVADA no acervo (ISS e IPTU, 5 guias conferidas contra o vencimento), nao de manual:
# por isso os gates sao os mais estritos disponiveis.
_DAMSP_SEGMENT = "1"
_DAMSP_COMPANY = "5701"


def damsp_due_date(barcode, amount, ref_date=None) -> "str | None":
    """Vencimento ('YYYY-MM-DD') codificado na linha digitavel de uma guia DAMSP, ou None.

    Exige TUDO: linha de 48 com os quatro DVs de bloco e o geral (a forma de 44 so tem o DV
    geral, que deixa ~1 em 11 leituras embaralhadas passar); segmento e convenio de Sao Paulo;
    valor embutido == `amount`; data valida a no maximo `_FATOR_MAX_DELTA_DAYS` de `ref_date`
    (default hoje). Existe porque a arrecadacao nao tem fator FEBRABAN e o modelo inverte
    dia/mes da data impressa (conta 2941: 10/12 gravado como 12/10). Funcao pura."""
    if len(re.sub(r"\D", "", str(barcode or ""))) != 48:
        return None
    if not arrecadacao_line_is_consistent(barcode):
        return None
    code = arrecadacao_44(barcode)
    if code[1] != _DAMSP_SEGMENT or code[15:19] != _DAMSP_COMPANY:
        return None
    value = amount_from_arrecadacao(barcode)
    try:
        if value is None or abs(float(amount) - value) > 0.01:
            return None
        due = datetime.strptime("20" + code[19:25], "%Y%m%d").date()
    except (TypeError, ValueError):
        return None
    ref = _coerce_date(ref_date) or datetime.now(timezone.utc).date()
    return due.isoformat() if abs((due - ref).days) <= _FATOR_MAX_DELTA_DAYS else None


DAMSP_DUE_NOTE_PREFIX = "Vencimento definido pelo código de barras da guia de São Paulo"


def damsp_due_date_note(read_due, code_due) -> str:
    """Nota da troca feita por `damsp_due_date` — redacao unica para extrator e gravacao."""
    return f"{DAMSP_DUE_NOTE_PREFIX}: {read_due or '—'} → {code_due}"


# Distancia maxima entre os 4 primeiros campos e o bloco fator+valor numa linha quebrada.
_BROKEN_LINE_GAP = 80


def _best_broken_line(head: str, blocks: list) -> str:
    """Linha digitavel QUEBRADA: qual bloco de 14 digitos completa os 4 primeiros campos?

    O ruido do meio pode ter 14 digitos proprios (CNPJ sem mascara). Vence o bloco cujo
    codigo fecha o DV geral e, entre eles, o de valor dentro da faixa plausivel; empate
    fica com o PRIMEIRO. Nunca devolve None: sem bloco que feche, quem julga o codigo sao as
    barreiras a jusante, e a pagina continua reconhecida como pagavel."""
    def rank(block):
        barcode = normalize_barcode_allow_misread(head + block)
        plausible = amount_from_barcode(barcode) is not None or int(block[4:]) == 0
        return (not barcode_dv_refuted(barcode), plausible)

    return head + max(blocks, key=rank)


def extract_linha_digitavel(text):
    """Linha digitavel do boleto (47 digitos em 5 campos).

    Extracao deterministica a partir do texto do PDF: e mais confiavel que o
    LLM para sequencias longas de digitos (campo critico de pagamento).
    Tenta 3 padroes para tolerar variações de extração do pdfplumber:
      1. Formato canonico: XXXXX.XXXXX XXXXX.XXXXXX XXXXX.XXXXXX X XXXXXXXXXXXXXX
      2. Sem pontos nos campos: XXXXX XXXXX XXXXX XXXXXX XXXXX XXXXXX X XXXXXXXXXXXXXX
      3. Separadores mistos (espaco ou ponto dentro dos grupos)
    """
    # Padrao 1: formato canonico com pontos — mais comum em PDFs digitais
    m = re.search(
        r"\d{5}\.\d{5}\s+\d{5}\.\d{6}\s+\d{5}\.\d{6}\s+\d\s+\d{14}",
        text)
    if m:
        return re.sub(r"\D", "", m.group())

    # Padrao 2: sem pontos, apenas espacos entre os subcampos
    m = re.search(
        r"\d{5} \d{5}\s+\d{5} \d{6}\s+\d{5} \d{6}\s+\d\s+\d{14}",
        text)
    if m:
        return re.sub(r"\D", "", m.group())

    # Padrao 3: separador flexivel (ponto OU espaco simples) dentro dos campos
    m = re.search(
        r"\d{5}[. ]\d{5}\s+\d{5}[. ]\d{6}\s+\d{5}[. ]\d{6}\s+\d\s+\d{14}",
        text)
    if m:
        return re.sub(r"\D", "", m.group())

    # Padrao 4: linha digitavel QUEBRADA em linhas — o nome do banco ("ITAU 341-7") ou outro
    # ruido se intercala entre os 4 primeiros campos e o campo final de 14 digitos (fator+valor).
    # Ex. (carne HYOSUNG): "34191.09099 11249.463834 38053.630000 1" / "ITAU 341-7" / "10510000356008".
    # Captura SO as duas partes e junta — o ruido do meio (com digitos) NAO entra.
    # Janela curta; entre os blocos isolados de 14 digitos dela, ver `_best_broken_line`.
    for m in re.finditer(
            r"\d{5}[. ]\d{5}\s+\d{5}[. ]\d{6}\s+\d{5}[. ]\d{6}\s+\d\b", text):
        head = re.sub(r"\D", "", m.group())
        tail = text[m.end():m.end() + _BROKEN_LINE_GAP + 15]
        blocks = [b.group() for b in re.finditer(r"\b\d{14}\b", tail)
                  if b.start() <= _BROKEN_LINE_GAP]
        if blocks:
            return _best_broken_line(head, blocks)

    # Padrao 5: separador ENTRE os campos tambem por PONTO (sem espaco nenhum) —
    # forma usada por e-mails HTML de fatura, em que a linha digitavel e um unico
    # token pontuado. Ex. (MOVVI, conta 693):
    #   "23793.39100.90000.004375.07000.842000.3.15250000018190"
    # Os padroes 1-4 exigem \s+ entre os campos e nao casam essa forma — o boleto
    # ficava sem barcode (perdendo a dedup por codigo de barras E o vencimento
    # autoritativo pelo fator FEBRABAN). Ultimo da ordem: so entra quando nenhum
    # dos anteriores casou, entao nao altera o resultado de nenhuma entrada atual.
    m = re.search(
        r"\d{5}[. ]\d{5}[.\s]+\d{5}[. ]\d{6}[.\s]+\d{5}[. ]\d{6}[.\s]+\d[.\s]+\d{14}",
        text)
    if m:
        return re.sub(r"\D", "", m.group())

    return None


def amount_from_barcode(barcode):
    """Valor (R$) a partir do codigo de barras bancario FEBRABAN de 44 digitos.

    Layout do codigo de barras de boleto bancario:
        banco(3) moeda(1) DV(1) fator_vencimento(4) valor(10) campo_livre(25)
    O valor ocupa as posicoes 10-19 (indices 9-18), em centavos. Deterministico
    e confiavel — recupera boletos cujo PDF nao expoe 'R$' legivel (fonte OCR-B,
    imagem), causa comum de 'sem_valor'.

    Restringe a boletos bancarios (moeda '9') para nao confundir com:
      - chave de acesso de NF-e/CT-e (44 digitos, sem campo de valor);
      - linha digitavel de arrecadacao (48 digitos, outro layout).
    Sanity-bound descarta lixo de uma eventual chave que passe no filtro de moeda.
    """
    if not barcode:
        return None
    d = re.sub(r"\D", "", str(barcode))
    if len(d) != 44 or d[3] != "9" or d[:3] == "000":
        return None  # nao e boleto bancario FEBRABAN
    try:
        valor = int(d[9:19]) / 100.0
    except ValueError:
        return None
    # Faixa plausivel: descarta valor zero e numeros absurdos (provavel chave NF-e).
    return valor if 0 < valor < 5_000_000 else None


# Fator de vencimento FEBRABAN (posicoes 6-9 do codigo de barras de boleto). E a data de
# vencimento codificada pelo EMISSOR — DETERMINISTICA, imune a inversao dia/mes que o Vision/
# OCR pode cometer ao ler a data IMPRESSA (falha grave: id 435 gravou 07/08 no lugar de 08/07).
# Duas bases por causa do reset da NT FEBRABAN (o fator chegou a 9999 em 21/02/2025 e voltou a
# 1000 em 22/02/2025). As duas candidatas ficam ~24 anos distantes, entao a escolha (mais proxima
# da data de referencia = emissao/extracao) e inequivoca.
_FATOR_BASE_ZERO  = date(1997, 10, 7)   # fator = dias desde aqui (fator 1000 = 03/07/2000)


_FATOR_RESET_BASE = date(2025, 2, 22)   # reset: fator 1000 = 22/02/2025


_FATOR_MAX_DELTA_DAYS = 730             # candidata deve estar a <= 2 anos do ref (rejeita a base errada)


def _coerce_date(value) -> "date | None":
    """Converte 'YYYY-MM-DD' / ISO-datetime em `date`, ou None."""
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def due_date_from_barcode(barcode, ref_date=None) -> "str | None":
    """Vencimento ('YYYY-MM-DD') a partir do FATOR DE VENCIMENTO do boleto bancario FEBRABAN
    (44 digitos, moeda '9'), ou None. Fonte AUTORITATIVA e deterministica — nao sofre inversao
    dia/mes como a data impressa. Trata o reset FEBRABAN escolhendo, entre a base antiga e a
    nova, a candidata mais proxima de `ref_date` (emissao/extracao; default hoje). None quando:
    nao e boleto bancario, fator 0 (a vista/sem vencimento) ou nenhuma candidata plausivel
    (a mais de `_FATOR_MAX_DELTA_DAYS` do ref)."""
    if not barcode:
        return None
    d = re.sub(r"\D", "", str(barcode))
    if len(d) != 44 or d[3] != "9" or d[:3] == "000":
        return None  # nao e boleto bancario FEBRABAN (chave NF-e/CT-e ou arrecadacao de 48)
    try:
        fator = int(d[5:9])
    except ValueError:
        return None
    if fator == 0:
        return None  # boleto a vista / sem fator de vencimento
    ref = _coerce_date(ref_date) or datetime.now(timezone.utc).date()
    cands = [_FATOR_BASE_ZERO + timedelta(days=fator)]
    if fator >= 1000:
        cands.append(_FATOR_RESET_BASE + timedelta(days=fator - 1000))
    plausible = [c for c in cands if abs((c - ref).days) <= _FATOR_MAX_DELTA_DAYS]
    if not plausible:
        return None
    return min(plausible, key=lambda c: abs((c - ref).days)).isoformat()


def barcode_self_refuted(barcode, amount, ref_date=None) -> bool:
    """O codigo de barras se REFUTA a si mesmo? (True = comprovadamente corrompido.)

    Existe para o OCR de boleto ESCANEADO, que insere/desloca digitos: o codigo continua
    com 44 digitos — passa no filtro de COMPRIMENTO — mas os campos saem deslocados. Sinal
    medido nos dados reais: valor exatamente 10x o do documento e fator de vencimento
    impossivel (5370, 5380, 5420) onde o correto era 1537.

    Dois testes INDEPENDENTES, e so refuta quando os DOIS falham:
      1. **valor** embutido (posicoes 10-19) confere com o `amount` lido do documento;
      2. **fator de vencimento** decodifica numa data plausivel (`due_date_from_barcode`,
         que ja trata o reset FEBRABAN e a distancia maxima do `ref_date`).

    A conjuncao e deliberada: um boleto legitimo cujo `amount` o extrator leu errado ainda
    tem fator plausivel, e um boleto sem valor no codigo ainda tem o valor conferindo por
    outra via. Exigir os dois evita apagar codigo bom — medido: dos 442 barcodes gravados,
    isto refuta 18 (todos `pdf_vision`) e preserva os 7 em que so o valor diverge
    (349 consistentes + 68 nao-boleto + 7 so-valor + 18 refutados = 442).

    Por que APAGAR e melhor que manter: o barcode e a impressao digital 1 da deduplicacao,
    a mais forte. Um codigo corrompido nao casa o boleto REAL quando ele chega pela 2a via
    — a dedup falha e nasce uma conta DUPLICADA. Sem barcode, a dedup cai nas impressoes 2
    e 3 (documento+valor, valor+vencimento), que funcionam. Codigo errado e pior que ausente.

    Retorna False quando a regra nao se aplica (chave NF-e/CT-e, arrecadacao de 48,
    comprimento invalido, None): nao ha o que refutar.
    """
    d = re.sub(r"\D", "", str(barcode or ""))
    if len(d) != 44 or d[3] != "9" or d[:3] == "000":
        return False                      # nao e boleto bancario FEBRABAN
    if amount not in (None, ""):
        try:
            valor = amount_from_barcode(d)
            if valor is not None and abs(valor - float(amount)) <= 0.01:
                return False              # o valor confirma o codigo
        except (TypeError, ValueError):
            pass                          # amount ilegivel: decide so pelo fator
    # Fator 0 = boleto A VISTA (sem vencimento embutido): legitimo, nao ha fator a
    # conferir. Sem esta saida o gate leria "ausencia de prova" como "prova de erro" e
    # apagaria o codigo de todo boleto a vista.
    if int(d[5:9]) == 0:
        return False
    return due_date_from_barcode(d, ref_date) is None


def authoritative_barcode_due_date(barcode, amount, ref_date=None,
                                   issue_date=None) -> "str | None":
    """Vencimento derivado do FATOR do barcode, mas SO quando o barcode e CONFIAVEL. Dois gates:

    1. **VALOR:** o valor embutido no barcode (`amount_from_barcode`, posicoes 10-19) bate com o
       `amount` extraido (tolerancia 1 centavo). Barcode MAL LIDO pelo OCR (boleto ESCANEADO ->
       pdf_vision) tem valor divergente -> None (id 463 CIPATEX: OCR deu valor R$ 2mi e fator errado,
       sobrescrevendo o vencimento correto por 2025-11-08).
    2. **PLAUSIBILIDADE:** o vencimento do fator NAO pode ser ANTERIOR a `issue_date` — um boleto
       nunca vence antes de emitido. Cobre o boleto SECURITIZADO/renegociado cujo fator da linha
       digitavel ficou o ORIGINAL (stale) e diverge do vencimento IMPRESSO (id 473/474 HYOSUNG:
       fator 1051 -> 2025-04-14 < emissao 2026-05-26 -> rejeitado; a data impressa 2026-07-21 vence).

    Sem valor no barcode / sem `amount` -> None (nao ha como cross-validar). Guard universal e
    deterministico. Combina os gates com `due_date_from_barcode` — fonte unica do vencimento
    autoritativo por barcode."""
    bc_due = due_date_from_barcode(barcode, ref_date)
    if not bc_due:
        return None
    bc_val = amount_from_barcode(barcode)
    if bc_val is None or amount is None or amount == "":
        return None
    try:
        if abs(float(bc_val) - float(amount)) > 0.01:
            return None  # gate 1: barcode inconsistente com o valor -> mal lido, nao confiavel
    except (TypeError, ValueError):
        return None
    iss = _coerce_date(issue_date)
    bd = _coerce_date(bc_due)
    if iss is not None and bd is not None and bd < iss:
        return None  # gate 2: venc < emissao (impossivel) -> fator stale/errado, nao confiavel
    return bc_due


# Teto de PRORROGACAO plausivel: o quanto o vencimento LIDO pode estar depois do fator do
# codigo de barras e ainda vencer a fonte deterministica. Casos medidos na RAINHA MARIA (6
# boletos prorrogados num unico lote): 1 a 14 dias. O teto e 4x o extremo observado — e nao
# 180 como na primeira versao: ali QUALQUER erro de leitura "para frente" (um digito de MES
# trocado desloca ate ~90 dias) era acolhido como prorrogacao, e o codigo de barras, que e a
# fonte deterministica, perdia para um palpite. Acima do teto o fator volta a mandar: numa
# prorrogacao real de mais de 60 dias o custo e uma data antiga e VISIVEL (a conta aparece
# vencida); no erro de leitura, o custo seria um vencimento que nunca chega — invisivel em
# KPI, aging e cobranca. A assimetria escolhe o erro que alguem enxerga.
_DUE_DATE_EXTENSION_MAX_DAYS = 60


# Quanto o fator pode estar A FRENTE da data lida por erro do EMISSOR, com a data impressa
# prevalecendo. Medido: 4 boletos de um mesmo carne (contas 2838-2841, Comercial Automotiva,
# 30/11/2026) imprimem dia 23 e codificam o fator do dia 24. Alargar este teto exige caso real:
# acima dele, data lida anterior ao fator segue tratada como leitura de campo vizinho.
_EMITTER_FACTOR_SKEW_MAX_DAYS = 1


def _day_month_swapped(a: "date", b: "date") -> bool:
    """As duas datas sao a MESMA com DIA e MES trocados? (08/07 x 07/08.)

    E a assinatura da falha do Vision/OCR ao ler a data IMPRESSA — id 435, que gravou
    07/08 no lugar de 08/07 e deu origem a autoridade do fator. Dia > 12 nao e trocavel
    (nao existe mes 13), entao o teste so casa o par realmente ambiguo."""
    return (a.year == b.year and a.day == b.month and a.month == b.day
            and a.month != a.day)


# Guias de TRIBUTO: o vencimento impresso e a DATA-LIMITE LEGAL de pagamento ("Pagar este
# documento ate"). Conjunto CANONICO para a decisao de vencimento — os dois call sites da
# politica (extrator e gravacao) o consultam por `is_tax_guide`, e um teste de paridade trava
# que ele cobre os conjuntos de guia de extract_pdf e read_emails. Inclui 'gps': a exclusao
# dela em read_emails e de FORNECEDOR (decisao do usuario), nao de prazo — prazo legal e prazo.
TAX_GUIDE_TYPES = frozenset({
    "tributo", "darf", "das", "gps", "gru", "dae", "gnre", "gare", "ipva", "iptu",
    "iss", "itbi", "simples nacional",
    "dar", "dare", "dar / dare", "dam", "duam", "dam / duam",
})


def is_tax_guide(document_type) -> bool:
    """True quando o `document_type` e uma guia de tributo (prazo impresso = data-limite legal)."""
    return str(document_type or "").strip().lower() in TAX_GUIDE_TYPES


def barcode_due_date_supersedes(read_due, bc_due, issue_date=None, *,
                                tax_guide: bool = False) -> bool:
    """O fator do codigo de barras deve SOBREPOR a data lida do documento? (True = sim.)

    FONTE UNICA da precedencia entre as duas datas de vencimento de um boleto. Existe porque
    a regra morava em DOIS lugares que decidiam sozinhos — `extract_pdf.apply_barcode_due_date`
    e `read_emails._apply_barcode_due_date`, este ultimo no choke point de gravacao. O de
    baixo REVERTIA o de cima: a precedencia da data impressa (`apply_text_due_date`) era
    desfeita na gravacao, e a assinatura disso e a nota DUPLICADA na conta 1613.

    O fator vence, como antes, quando a data lida nao se sustenta:
      - AUSENTE ou ilegivel — o fator e a unica fonte;
      - ANTERIOR a emissao — boleto nao vence antes de emitido;
      - INVERSAO dia/mes do fator — a falha classica do Vision (id 435);
      - ANTERIOR ao fator — prorrogacao anda para FRENTE; data lida mais cedo e leitura de
        campo vizinho ('Data do Documento', 'Data Processamento'), nao vencimento. Excecao:
        ate `_EMITTER_FACTOR_SKEW_MAX_DAYS` antes do fator E depois da emissao conhecida, e o
        emissor que codificou o fator adiantado (contas 2838-2841) — vence a data impressa;
      - mais de `_DUE_DATE_EXTENSION_MAX_DAYS` DEPOIS do fator — prorrogacao implausivel
        (assinatura de digito de ano trocado).

    Fora disso vence a data LIDA: uma data POSTERIOR e plausivel e uma PRORROGACAO, e o fator
    do codigo nao acompanha a prorrogacao — o emissor reimprime a data nova (e os juros "a
    partir de" dela) mantendo o fator ORIGINAL na linha digitavel. Tratar o fator como
    autoritativo ali fazia a conta nascer com a data VELHA e aparecer vencida; medido: 6
    boletos da RAINHA MARIA num lote, mais a conta 1029, corrigida A MAO em 14/08/2026.

    🔴 `tax_guide=True` (guia de TRIBUTO): o fator NUNCA empurra o vencimento para DEPOIS da
    data lida. Ali a data impressa e a data-limite LEGAL ("Pagar este documento ate") — o DAS
    do Simples traz linha digitavel em formato BANCARIO (nao a arrecadacao com '8', que tem
    regra propria), com DV e valor corretos, e fator ~3 semanas a frente do prazo. A regra
    "data lida anterior ao fator = campo vizinho" gravava o prazo DEPOIS do legal: pagamento
    em atraso, com multa e juros, sem erro nenhum (conta 1757: 29/09 -> 22/10; conta 607:
    20/07 -> 28/07). O vies e o seguro: guia lida cedo demais e paga antes; tarde demais,
    paga com multa. As demais saidas (sem data lida, inversao dia/mes, >60 dias) seguem.

    `bc_due` invalida/ausente => False: nao ha o que sobrepor. Funcao pura."""
    bc = _coerce_date(bc_due)
    if bc is None:
        return False
    read = _coerce_date(read_due)
    if read is None:
        return True                       # sem data lida, o fator e a unica fonte
    iss = _coerce_date(issue_date)
    if iss is not None and read < iss:
        return True                       # data lida impossivel (antes da emissao)
    if _day_month_swapped(read, bc):
        return True                       # inversao dia/mes (id 435)
    if read < bc:
        if tax_guide:
            return False                  # guia: o prazo legal impresso vence
        # Campo vizinho ('Data do Documento'/'Data Processamento') repete a emissao; uma data
        # posterior a ela e colada no fator e a ficha de um fator adiantado pelo emissor. Sem
        # emissao nao ha como separar os dois casos, e o fator segue vencendo.
        emitter_skew = (iss is not None and read > iss
                        and (bc - read).days <= _EMITTER_FACTOR_SKEW_MAX_DAYS)
        return not emitter_skew
    return (read - bc).days > _DUE_DATE_EXTENSION_MAX_DAYS


def reissue_echoes_emitter_skew(old_due, new_due, bc_due) -> bool:
    """A "reemissao" so ecoa o fator adiantado pelo emissor? (True = NAO mover o vencimento.)

    Mesmo boleto (barcode identico, conferido por quem chama) lido duas vezes: a conta guarda a
    data IMPRESSA (`barcode_due_date_supersedes` a preservou) e uma 2a leitura sem emissao ou
    sem vencimento devolve o FATOR, 1 dia a frente. Sem esta guarda a dedup lia isso como
    prorrogacao e regravava o vencimento, ate de conta paga, deixando a nota "Vencimento gravado
    <impresso>" contradizendo a coluna. So casa quando a data nova E o fator e esta a no maximo
    `_EMITTER_FACTOR_SKEW_MAX_DAYS` dia(s) a frente da gravada: prorrogacao real vai alem do fator.
    Datas invalidas/ausentes => False (comportamento anterior). Funcao pura."""
    old, new, bc = _coerce_date(old_due), _coerce_date(new_due), _coerce_date(bc_due)
    if old is None or new is None or bc is None or new != bc:
        return False
    return 0 < (new - old).days <= _EMITTER_FACTOR_SKEW_MAX_DAYS


# Prefixos CANONICOS das notas de decisao de vencimento. A nota descreve um ESTADO ("a data
# gravada e esta, e diverge do fator"), nao um evento — entao ela e SUBSTITUIDA, nunca
# acumulada: a data pode mudar de novo depois (o regex do texto vence o LLM, e a gravacao
# reavalia tudo), e a nota antiga passaria a citar uma data que nao e a do registro. Era o que
# acontecia: sobravam duas notas com datas diferentes, e a coluna "Observações" — a unica
# instrucao que o operador tem para ir conferir o papel — contradizia o proprio vencimento.
DUE_DATE_NOTE_PREFIXES = (
    "Vencimento gravado",
    "Vencimento IMPRESSO mantido",                            # redacao anterior, ainda no acervo
    "Vencimento corrigido pelo código de barras",
    "Vencimento corrigido pelo codigo de barras",             # grafia sem acento, ainda no acervo
    "Vencimento definido pelo código de barras da guia de São Paulo",   # DAMSP_DUE_NOTE_PREFIX
    "Dia e mês corrigidos pela releitura dedicada da data",   # extract_pdf.DUE_DATE_SWAP_NOTE_PREFIX
    "Releitura da data leu",                                  # extract_pdf.DUE_DATE_DIVERGES_NOTE_PREFIX
    "Vencimento sem confirmação",                             # extract_pdf.DUE_DATE_UNCONFIRMED_NOTE
)


# Subconjunto do desfecho "o fator SOBREPOS a data lida" (as duas grafias do acervo).
_DUE_DATE_CORRECTED_PREFIXES = tuple(
    p for p in DUE_DATE_NOTE_PREFIXES if p.startswith("Vencimento corrigido"))


def strip_due_date_notes(processing_notes, keep_corrected_to=None) -> "str | None":
    """Remove os segmentos de nota de DECISAO de vencimento, preservando todos os outros.

    `keep_corrected_to` (data ISO): preserva a nota "corrigido pelo codigo de barras" cujo
    DESTINO e essa data. 🔴 E o caso da gravacao que encontra a data JA corrigida pelo
    extrator: a nota ainda descreve o registro, e quem grava nao tem mais a data lida original
    para reescreve-la — apaga-la levava a troca ao banco sem rastro nenhum.

    Segmentos sao separados por ' | ' (idioma do pipeline). Devolve None quando nao sobra
    nada — a coluna aceita NULL e uma string vazia apareceria como observacao em branco."""
    if not processing_notes:
        return None

    def _mantem(seg: str) -> bool:
        s = seg.strip()
        if not s.startswith(DUE_DATE_NOTE_PREFIXES):
            return True
        return bool(keep_corrected_to) and s.startswith(_DUE_DATE_CORRECTED_PREFIXES) and (
            s.endswith(f"→ {keep_corrected_to}") or s.endswith(f"-> {keep_corrected_to}"))

    mantidos = [p for p in str(processing_notes).split(" | ") if _mantem(p)]
    return " | ".join(mantidos) or None


def due_date_extension_note(read_due, bc_due) -> str:
    """Nota de auditoria da divergencia PRESERVADA (data lida mantida sobre o fator).

    Vive aqui, junto da politica, porque os dois call sites (extrator e gravacao) a escrevem:
    duas redacoes divergiriam no primeiro ajuste e a ressalva viraria duas notas diferentes
    para o mesmo fato. A divergencia NUNCA e silenciosa — e o que permite conferir no papel.

    🔴 A redacao declara o que foi OBSERVADO, nao a causa. A versao anterior afirmava "boleto
    prorrogado/reemitido pelo beneficiario" — uma explicacao plausivel que o codigo nao tem
    como provar: a mesma divergencia sai de uma leitura errada da data. Nota que afirma causa
    dirige a conferencia para o lugar errado."""
    return (f"Vencimento gravado {read_due} conforme lido no documento — diverge do fator do "
            f"código de barras ({bc_due}); confira o papel")


# Prefixo CANONICO da nota de codigo de barras descartado — e a marca que sobrevive ao CSV e
# chega ao gravador. 🔴 Ela nao e cosmetica: `read_emails.find_financial_duplicate` a LE para
# saber que o documento TINHA um codigo (so nao confiavel) e nao deixar a 3a impressao digital
# (fornecedor+valor+vencimento, sem veto por nosso numero) fundi-lo com um boleto IRMAO de
# mesmo valor e vencimento. Sem isso, descartar o codigo de um boleto REAL o transformava em
# "documento sem linha digitavel", que a impressao 3 trata como nunca sendo um 2o pagavel —
# e a conta sumia em silencio. Medido: 40 grupos (fornecedor, valor, vencimento) com mais de
# um boleto na base; o grupo 648/649/650/652 (sk 1262, R$ 227,85) perderia 3 contas.
BARCODE_DISCARDED_NOTE_PREFIX = "Código de barras descartado"


def barcode_discarded_note(motivo: str) -> str:
    """Nota de descarte do codigo de barras, com o prefixo canonico acima."""
    return f"{BARCODE_DISCARDED_NOTE_PREFIX} — {motivo}"


def barcode_was_discarded(processing_notes) -> bool:
    """O registro TINHA codigo de barras e ele foi descartado? (Le a marca canonica.)

    Contrato de tres camadas — extrator escreve, CSV transporta, gravador le. Comparacao por
    prefixo, nao por igualdade: o motivo varia (auto-refutacao x DV), e a mesma consequencia
    vale para os dois."""
    return BARCODE_DISCARDED_NOTE_PREFIX in (processing_notes or "")


def due_date_corrected_note(read_due, bc_due) -> str:
    """Nota do desfecho oposto: o fator SOBREPOS a data lida.

    Mesma razao de estar aqui — a frase era escrita em DUAS grafias (uma acentuada no
    extrator, outra sem acento no gravador), e a comparacao por texto nao as reconhecia como
    a mesma nota: a conta 1613 gravou as duas, lado a lado. Uma redacao so torna a checagem
    de duplicidade possivel."""
    return (f"Vencimento corrigido pelo código de barras (fator FEBRABAN): "
            f"{read_due or '—'} → {bc_due}")


# Leitura da nota acima (e da grafia antiga "->"). Ancorada no FIM do segmento: a origem e a
# data imediatamente antes da seta, o destino fecha o segmento.
_CORRECTED_NOTE_DATES_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\s*(?:→|->)\s*(\d{4}-\d{2}-\d{2})\s*$")


def due_date_corrected_from(processing_notes, bc_due) -> "str | None":
    """Data LIDA que a nota "corrigido pelo codigo de barras" registrou ao trocar para `bc_due`.

    Existe porque a decisao de vencimento roda em DUAS camadas e o TIPO do documento pode mudar
    entre elas: o extrator decide com o tipo lido do PDF, e a gravacao reclassifica pelo
    acronimo do ASSUNTO (DAS/DARF...). Um DAS lido como 'boleto' saia do extrator com o fator ja
    aplicado, e a gravacao — ja vendo 'das' — encontrava `due_date == fator` sem a data impressa
    para devolver. A nota e o unico lugar onde ela sobrevive ao CSV; ler e escrever a nota no
    MESMO modulo mantem o contrato de uma redacao so.

    Devolve None quando nao ha nota com esse destino, quando a origem era vazia ('—') ou quando
    a data nao e valida — nunca inventa uma origem."""
    target = _coerce_date(bc_due)
    if target is None or not processing_notes:
        return None
    for seg in str(processing_notes).split(" | "):
        s = seg.strip()
        if not s.startswith(_DUE_DATE_CORRECTED_PREFIXES):
            continue
        m = _CORRECTED_NOTE_DATES_RE.search(s)
        if not m or _coerce_date(m.group(2)) != target:
            continue
        origin = _coerce_date(m.group(1))
        return origin.isoformat() if origin else None
    return None


def _due_date_plausible(due, issue) -> bool:
    """True se o vencimento nao e ANTERIOR a emissao (boleto nunca vence antes de emitido).
    Sem emissao -> True (nao ha como validar)."""
    d = _coerce_date(due)
    if d is None:
        return False
    i = _coerce_date(issue)
    return i is None or d >= i


def is_boleto_barcode(barcode) -> bool:
    """True quando o codigo e um BOLETO pagavel (nao chave NF-e/CT-e).

    Aceita 48 digitos (linha digitavel de arrecadacao — guia/tributo/concessionaria)
    ou 44 FEBRABAN (moeda '9', banco != '000'). Uma linha digitavel de 47 ja foi
    convertida para 44 FEBRABAN por normalize_barcode, entrando por este ramo.
    Uma chave de acesso NF-e/CT-e (44 digitos, moeda != '9') NAO casa — segue pix.
    """
    if not barcode:
        return False
    d = re.sub(r"\D", "", str(barcode))
    if len(d) == 48:
        # MESMO invariante de normalize_barcode: arrecadacao FEBRABAN comeca por '8'
        # (identificador de produto). Sem ele, qualquer sequencia de 48 digitos —
        # inclusive a colada por captura frouxa, ou um numero longo de tabela — seria
        # tratada como pagavel. A regra vive nos dois pontos porque esta funcao tambem
        # julga texto CRU, que nao passou por normalize_barcode
        # (ex.: _text_arrecadacao_barcode, na deteccao de pagina pagavel).
        return d.startswith("8")
    return len(d) == 44 and d[3] == "9" and d[:3] != "000"


# Guias FEDERAIS: so se recolhem por codigo de ARRECADACAO (comeca por '8') ou PIX.
FEDERAL_GUIDE_TYPES = frozenset({"darf", "das", "gps", "simples nacional"})


def is_bank_slip_on_federal_guide(document_type, barcode) -> bool:
    """True quando uma guia federal traz BOLETO DE BANCO como linha digitavel.

    Sinal forte de guia falsa (phishing que imita o PGDAS e cobra num banco comercial): medido
    em 30/11/2026, 33 contas `das` assim e NENHUMA com arrecadacao. Guias municipais, estaduais
    e custas judiciais com boleto bancario sao legitimas e ficam fora do conjunto.

    Nao julga o DV: o layout falso costuma sair com DV refutado pela extracao. Um codigo de 44
    digitos iniciado em '8' e arrecadacao, mesmo com '9' na 4a posicao. Funcao pura."""
    if str(document_type or "").strip().lower() not in FEDERAL_GUIDE_TYPES:
        return False
    d = re.sub(r"\D", "", str(barcode or ""))
    return len(d) == 44 and not d.startswith("8") and is_boleto_barcode(d)
