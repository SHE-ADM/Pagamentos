-- =============================================================
-- 156_anexos_trocados_521_1591_2373.sql
-- Curadoria de dados (sem DDL): corrige os anexos de tres contas.
--
-- Projeto: pagamentos | Data: 2026-11-28
--
-- POR QUE EXISTE (medicao somente leitura de 2026-11-28):
--   521  — o envio antigo SOBRESCREVIA o objeto de mesmo nome: a conta exibia o boleto da conta
--          525. O original foi republicado, com o hash do conteudo no nome, a partir do cache do
--          DEV (codigo de barras e valor conferidos). 🔴 O objeto novo precisa estar no bucket
--          ANTES desta migration (sonda P1).
--   2373 — exibia a NFS-e 57, da conta 2396. O documento correto (DANFE 2752) ja estava no bucket,
--          sem vinculo.
--   1591 — o 2o vinculo apontava para objeto inexistente; o 1o esta integro.
--
-- Os vinculos errados saem por EXCLUSAO LOGICA (o historico fica). O objeto antigo da 521 segue no
-- bucket: e o documento correto da conta 525, que nao muda.
--
-- Reexecucao (ou base sem essas linhas) = 0 linhas e sondas verdes.
-- =============================================================

BEGIN;

CREATE TEMP TABLE _m156_conta ON COMMIT DROP AS
SELECT id, to_jsonb(c) - 'source_file' - 'updated_at' AS resto
FROM   public.financial_account_control c
WHERE  id IN (521, 525, 1591, 2373, 2396);

DO $$
DECLARE
  c_antigo CONSTANT TEXT := 'webmail_1o_ENVIO_-_Acesso_a_faturas_vi_20260713_link.pdf';
  c_novo   CONSTANT TEXT := 'webmail_1o_ENVIO_-_Acesso_a_faturas_vi_20260713_link_e1d8eee2bad9.pdf';
  c_nfs57  CONSTANT TEXT := 'estela_LE_BIANCO_-_PAGAMENTO_FORNECED_20261106_NF_57.pdf';
  c_nf2752 CONSTANT TEXT := 'estela_LE_BIANCO_-_PAGAMENTO_FORNECED_20261106_NF_2752.pdf';
  c_ipi    CONSTANT TEXT := 'barbara_ENC_boleto_Protocolo_Pedido_de_20260921_IPI.pdf';
  c_ipi2   CONSTANT TEXT := 'barbara_ENC_boleto_Protocolo_Pedido_de_20260921_IPI_2.pdf';
  v_antes   BIGINT;
  v_depois  BIGINT;
  v_n       BIGINT;
BEGIN
  -- Estado de partida: os tres vinculos errados ativos (a corrigir) ou nenhum (ja aplicada).
  SELECT count(*) INTO v_antes
  FROM   public.financial_account_attachment
  WHERE  deleted_at IS NULL
    AND  (id, account_id, storage_key) IN
         ((248, 521, c_antigo), (1526, 2373, c_nfs57), (925, 1591, c_ipi2));

  IF v_antes = 0 THEN
    RAISE NOTICE 'm156: nada a corrigir';
    RETURN;
  END IF;

  -- P0: conjunto parcial = alguem mexeu; nao adivinhar.
  IF v_antes <> 3 THEN
    RAISE EXCEPTION 'P0: esperado 3 vinculos errados ativos, achei %', v_antes;
  END IF;

  -- P1: os objetos de destino existem, com o tamanho medido; o do 1591 que sai nao existe.
  SELECT count(*) INTO v_n
  FROM   storage.objects
  WHERE  bucket_id = 'attachments'
    AND  (name, (metadata->>'size')::bigint) IN
         ((c_novo, 59698), (c_nf2752, 33390), (c_ipi, 106848));
  IF v_n <> 3 THEN
    RAISE EXCEPTION 'P1: esperado 3 objetos de destino no bucket, achei %', v_n;
  END IF;
  IF EXISTS (SELECT 1 FROM storage.objects WHERE bucket_id = 'attachments' AND name = c_ipi2) THEN
    RAISE EXCEPTION 'P1: o objeto % existe; o vinculo 925 nao deve sair', c_ipi2;
  END IF;

  -- P2: a 1591 continua com o anexo integro.
  IF NOT EXISTS (SELECT 1 FROM public.financial_account_attachment
                 WHERE account_id = 1591 AND storage_key = c_ipi AND deleted_at IS NULL) THEN
    RAISE EXCEPTION 'P2: conta 1591 sem o anexo integro';
  END IF;

  INSERT INTO public.financial_account_attachment
         (account_id, storage_key, file_name, mime_type, size_bytes, origin, uploaded_by)
  SELECT a.account_id, n.chave, n.chave, 'application/pdf', n.tamanho, a.origin, a.uploaded_by
  FROM   public.financial_account_attachment a
  JOIN   (VALUES (248, c_novo, 59698), (1526, c_nf2752, 33390)) AS n(id, chave, tamanho)
         ON n.id = a.id;
  GET DIAGNOSTICS v_n = ROW_COUNT;
  IF v_n <> 2 THEN
    RAISE EXCEPTION 'P3: % vinculo(s) novo(s), esperado 2', v_n;
  END IF;

  UPDATE public.financial_account_attachment
  SET    deleted_at = now()
  WHERE  id IN (248, 1526, 925) AND deleted_at IS NULL;
  GET DIAGNOSTICS v_n = ROW_COUNT;
  IF v_n <> 3 THEN
    RAISE EXCEPTION 'P4: % vinculo(s) removido(s), esperado 3', v_n;
  END IF;

  UPDATE public.financial_account_control
  SET    source_file = c_novo
  WHERE  id = 521 AND source_file = c_antigo;
  GET DIAGNOSTICS v_n = ROW_COUNT;
  IF v_n <> 1 THEN
    RAISE EXCEPTION 'P5: source_file da 521 nao foi atualizado';
  END IF;

  -- P6: cada conta fica com exatamente o anexo certo.
  SELECT count(*) INTO v_depois
  FROM   (SELECT account_id, string_agg(storage_key, ',' ORDER BY storage_key) AS chaves
          FROM   public.financial_account_attachment
          WHERE  account_id IN (521, 525, 1591, 2373, 2396) AND deleted_at IS NULL
          GROUP  BY account_id) f
  WHERE  (f.account_id, f.chaves) IN
         ((521, c_novo), (525, c_antigo), (1591, c_ipi), (2373, c_nf2752), (2396, c_nfs57));
  IF v_depois <> 5 THEN
    RAISE EXCEPTION 'P6: % de 5 contas com o anexo esperado', v_depois;
  END IF;

  -- P7: nenhuma outra coluna das contas mudou (situacao, pagamento, empresa, autoria).
  SELECT count(*) INTO v_n
  FROM   _m156_conta b
  JOIN   public.financial_account_control c ON c.id = b.id
  WHERE  to_jsonb(c) - 'source_file' - 'updated_at' IS DISTINCT FROM b.resto;
  IF v_n > 0 THEN
    RAISE EXCEPTION 'P7: % conta(s) com coluna alterada alem de source_file', v_n;
  END IF;

  RAISE NOTICE 'm156: 2 vinculos novos, 3 removidos, 1 source_file';
END $$;

COMMIT;
