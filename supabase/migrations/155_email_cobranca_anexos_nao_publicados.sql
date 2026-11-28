-- =============================================================
-- 155_email_cobranca_anexos_nao_publicados.sql
-- Curadoria de dados (sem DDL): nos e-mails ignorados pela conversa da cobranca propria, move os
-- nomes de anexo NUNCA publicados de `attachment_names` para `notes`.
--
-- Projeto: pagamentos | Data: 2026-11-28
--
-- POR QUE EXISTE: o reader ignora essa conversa ANTES do upload, mas gravava os nomes em
--   `attachment_names`. A tela /emails oferecia um botao para um objeto que nao existe. O reader
--   foi corrigido em `process_message`; esta migration alinha as linhas ja gravadas.
--
-- MEDIDO ANTES (2026-11-28, somente leitura): 33 e-mails, 36 nomes, todos ausentes do bucket.
--
-- ESCOPO: lista fechada de ids. E-mail da mesma classe gravado depois da medicao fica FORA.
--
-- Reversivel: os nomes ficam em `notes`, apos "Anexos não publicados: ", separados por virgula.
-- Reexecucao (ou base sem essas linhas) = 0 linhas e sondas verdes.
-- =============================================================

BEGIN;

-- Conjunto congelado ANTES do UPDATE: ele altera a coluna do proprio predicado.
CREATE TEMP TABLE _m155_antes ON COMMIT DROP AS
SELECT id, status, has_attachment, notes, attachment_names
FROM   public.email_control
WHERE  id IN (3434, 3512, 3521, 3524, 3525, 3526, 3527, 3528, 3529, 3530, 3532,
              3560, 3565, 3739, 3851, 3886, 3924, 3925, 3927, 3928, 3929, 3930,
              3931, 3932, 3933, 3934, 3936, 3937, 3973, 3978, 3986, 4021, 4041)
  AND  attachment_names IS NOT NULL;

DO $$
DECLARE
  v_linhas     BIGINT;
  v_nomes      BIGINT;
  v_publicados BIGINT;
  v_alteradas  BIGINT;
  v_erradas    BIGINT;
BEGIN
  SELECT count(*), COALESCE(sum(cardinality(string_to_array(attachment_names, ' | '))), 0)
  INTO   v_linhas, v_nomes
  FROM   _m155_antes;

  -- P0: o conjunto e o medido, ou vazio (ja aplicada). Parcial = alguem mexeu: nao adivinhar.
  IF NOT (v_linhas = 0 OR (v_linhas = 33 AND v_nomes = 36)) THEN
    RAISE EXCEPTION 'P0: conjunto inesperado (% linhas, % nomes)', v_linhas, v_nomes;
  END IF;

  -- P0b: todas continuam sendo da regra da cobranca propria.
  SELECT count(*) INTO v_erradas
  FROM   _m155_antes
  WHERE  status IS DISTINCT FROM 'ignorado'
     OR  notes IS NULL
     OR  NOT (notes LIKE 'Conversa interna sobre a cobran%' OR notes LIKE 'Resposta de cliente%');
  IF v_erradas > 0 THEN
    RAISE EXCEPTION 'P0b: % linha(s) fora da classe esperada', v_erradas;
  END IF;

  -- P0c (anti-vacuidade): o bucket e visivel a esta sessao; sem isto "nenhum publicado" nao prova.
  IF v_linhas > 0
     AND NOT EXISTS (SELECT 1 FROM storage.objects WHERE bucket_id = 'attachments') THEN
    RAISE EXCEPTION 'P0c: bucket attachments sem objetos visiveis';
  END IF;

  -- P0d: NENHUM dos nomes existe no bucket (se existir, o botao abre algo e o nome fica).
  SELECT count(*) INTO v_publicados
  FROM   _m155_antes a
  CROSS  JOIN LATERAL unnest(string_to_array(a.attachment_names, ' | ')) AS n(nome)
  JOIN   storage.objects o ON o.bucket_id = 'attachments' AND o.name = btrim(n.nome);
  IF v_publicados > 0 THEN
    RAISE EXCEPTION 'P0d: % nome(s) existem no bucket', v_publicados;
  END IF;

  UPDATE public.email_control e
  SET    notes = e.notes || ' | Anexos não publicados: '
                 || array_to_string(string_to_array(e.attachment_names, ' | '), ', '),
         attachment_names = NULL
  FROM   _m155_antes a
  WHERE  e.id = a.id
    AND  e.attachment_names = a.attachment_names;
  GET DIAGNOSTICS v_alteradas = ROW_COUNT;

  -- P1: exatamente o conjunto congelado.
  IF v_alteradas <> v_linhas THEN
    RAISE EXCEPTION 'P1: % linha(s) alterada(s), esperado %', v_alteradas, v_linhas;
  END IF;

  -- P2: nomes preservados nas observacoes, campo vazio, status e has_attachment intactos.
  SELECT count(*) INTO v_erradas
  FROM   _m155_antes a
  JOIN   public.email_control e ON e.id = a.id
  WHERE  e.attachment_names IS NOT NULL
     OR  e.status IS DISTINCT FROM a.status
     OR  e.has_attachment IS DISTINCT FROM a.has_attachment
     OR  e.notes IS DISTINCT FROM a.notes || ' | Anexos não publicados: '
                                  || replace(a.attachment_names, ' | ', ', ');
  IF v_erradas > 0 THEN
    RAISE EXCEPTION 'P2: % linha(s) com estado final incorreto', v_erradas;
  END IF;

  RAISE NOTICE 'm155: % linha(s), % nome(s)', v_alteradas, v_nomes;
END $$;

COMMIT;
