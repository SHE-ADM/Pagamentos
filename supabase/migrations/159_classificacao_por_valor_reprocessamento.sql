-- =============================================================
-- 159_classificacao_por_valor_reprocessamento.sql
-- A regra da 158 vale SO na inclusao: o UPSERT de reprocessamento preserva o par.
--
-- Projeto: pagamentos | Data: 2026-11-30
--
-- POR QUE EXISTE
--   O leitor grava por UPSERT (on_conflict = gmail_message_id). O BEFORE INSERT roda tambem para
--   a linha EXCLUDED, entao reprocessar um e-mail de fornecedor marcado levava o par calculado
--   pela trigger (conta mais recente de mesmo valor, ou 0/0) para uma conta JA EXISTENTE,
--   apagando a classificacao dela. A regra decidida e' "so na inclusao; contas existentes nao
--   sao alteradas".
--
-- REGRA
--   Se ja existe conta com o mesmo gmail_message_id, a linha proposta recebe o par DESSA conta
--   (o UPSERT regrava o que ja estava). O restante e' identico a 158.
--
--   gmail_message_id NULL nunca casa (inclusao manual).
--
-- Reexecutavel. Depende da 158.
-- =============================================================

BEGIN;

CREATE TEMP TABLE _m159_antes ON COMMIT DROP AS
SELECT id, cost_center_id, chart_account_id, status_id, amount
FROM   public.financial_account_control;

CREATE OR REPLACE FUNCTION public.fn_set_classification_by_amount()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
  v_cost_center   public.financial_account_control.cost_center_id%TYPE;
  v_chart_account public.financial_account_control.chart_account_id%TYPE;
BEGIN
  IF NOT EXISTS (SELECT 1 FROM public.supplier s
                 WHERE s.sk_supplier = NEW.sk_supplier AND s.classification_by_amount) THEN
    RETURN NEW;
  END IF;

  -- UPSERT sobre conta existente: nao e' inclusao, o par dela fica como esta.
  SELECT f.cost_center_id, f.chart_account_id
  INTO   v_cost_center, v_chart_account
  FROM   public.financial_account_control f
  WHERE  f.gmail_message_id = NEW.gmail_message_id;

  IF FOUND THEN
    NEW.cost_center_id   := v_cost_center;
    NEW.chart_account_id := v_chart_account;
    RETURN NEW;
  END IF;

  -- amount NULL nao casa referencia nenhuma e termina em 0/0.
  SELECT f.cost_center_id, f.chart_account_id
  INTO   v_cost_center, v_chart_account
  FROM   public.financial_account_control f
  WHERE  f.sk_supplier = NEW.sk_supplier
    AND  f.amount = NEW.amount
    AND  f.status_id <> 9            -- cancelada nao serve de referencia
    AND  f.cost_center_id > 0
    AND  f.chart_account_id > 0
  ORDER  BY f.created_at DESC, f.id DESC
  LIMIT  1;

  NEW.cost_center_id   := COALESCE(v_cost_center, 0);
  NEW.chart_account_id := COALESCE(v_chart_account, 0);
  RETURN NEW;
END;
$$;

REVOKE EXECUTE ON FUNCTION public.fn_set_classification_by_amount()
  FROM PUBLIC, anon, authenticated, service_role;

-- ── Sondas ───────────────────────────────────────────────────────────────────
DO $$
DECLARE
  c_flagged CONSTANT BIGINT := 1204;
  c_amount  CONSTANT NUMERIC(15,2) := 987654.32;   -- valor inexistente na base
  c_key     CONSTANT TEXT := 'm159-sonda';
  v_id      BIGINT;
  v_again   BIGINT;
  v_cc      INTEGER;
  v_ca      INTEGER;
  v_amount  NUMERIC(15,2);
  v_n       BIGINT;
BEGIN
  SELECT count(*) INTO v_n FROM public.supplier WHERE sk_supplier = c_flagged AND classification_by_amount;
  IF v_n = 0 THEN
    RAISE NOTICE 'm159: fornecedor % ausente ou sem a marca — sondas de comportamento puladas', c_flagged;
    RETURN;
  END IF;

  -- P0: o valor e a chave de sonda nao existem.
  IF EXISTS (SELECT 1 FROM public.financial_account_control
             WHERE amount IN (c_amount, c_amount + 1) OR gmail_message_id = c_key) THEN
    RAISE EXCEPTION 'P0: o valor ou a chave de sonda ja existe na base';
  END IF;

  BEGIN  -- subtransacao DESFEITA ao final
    INSERT INTO public.financial_account_control (gmail_message_id, sk_supplier, amount, due_date)
    VALUES (c_key, c_flagged, c_amount, CURRENT_DATE)
    RETURNING id INTO v_id;
    UPDATE public.financial_account_control
    SET cost_center_id = 5, chart_account_id = 459 WHERE id = v_id;

    -- P1: reprocessar (UPSERT que leva o par e muda o valor) preserva o par e atualiza o resto.
    INSERT INTO public.financial_account_control
      (gmail_message_id, sk_supplier, amount, cost_center_id, chart_account_id, due_date)
    VALUES (c_key, c_flagged, c_amount + 1, 14, 116, CURRENT_DATE)
    ON CONFLICT (gmail_message_id) DO UPDATE
      SET amount           = EXCLUDED.amount,
          cost_center_id   = EXCLUDED.cost_center_id,
          chart_account_id = EXCLUDED.chart_account_id
    RETURNING id, cost_center_id, chart_account_id, amount INTO v_again, v_cc, v_ca, v_amount;
    IF v_again <> v_id OR (v_cc, v_ca) IS DISTINCT FROM (5, 459) OR v_amount <> c_amount + 1 THEN
      RAISE EXCEPTION 'P1: UPSERT resultou em id % par %/% valor %', v_again, v_cc, v_ca, v_amount;
    END IF;

    -- P2: chave nova continua sendo inclusao e segue a regra (copia a referencia).
    INSERT INTO public.financial_account_control
      (gmail_message_id, sk_supplier, amount, cost_center_id, chart_account_id, due_date)
    VALUES (c_key || '#2', c_flagged, c_amount + 1, 14, 116, CURRENT_DATE)
    RETURNING cost_center_id, chart_account_id INTO v_cc, v_ca;
    IF (v_cc, v_ca) IS DISTINCT FROM (5, 459) THEN
      RAISE EXCEPTION 'P2: esperado 5/459, veio %/%', v_cc, v_ca;
    END IF;

    -- P3: sem chave (inclusao manual) e sem referencia => 0/0.
    INSERT INTO public.financial_account_control
      (sk_supplier, amount, cost_center_id, chart_account_id, due_date)
    VALUES (c_flagged, c_amount, 14, 116, CURRENT_DATE)
    RETURNING cost_center_id, chart_account_id INTO v_cc, v_ca;
    IF (v_cc, v_ca) IS DISTINCT FROM (0, 0) THEN
      RAISE EXCEPTION 'P3: inclusao sem referencia ficou %/%', v_cc, v_ca;
    END IF;

    RAISE EXCEPTION USING ERRCODE = 'P0099', MESSAGE = 'desfazer sondas';
  EXCEPTION
    WHEN SQLSTATE 'P0099' THEN NULL;
  END;

  -- P4: nenhuma conta existente mudou e nenhuma linha de sonda sobrou.
  SELECT count(*) INTO v_n
  FROM   _m159_antes a
  FULL   JOIN public.financial_account_control f ON f.id = a.id
  WHERE  a.id IS NULL OR f.id IS NULL
     OR  (a.cost_center_id, a.chart_account_id, a.status_id, a.amount)
         IS DISTINCT FROM (f.cost_center_id, f.chart_account_id, f.status_id, f.amount);
  IF v_n <> 0 THEN
    RAISE EXCEPTION 'P4: % conta(s) diferente(s) do estado inicial', v_n;
  END IF;

  RAISE NOTICE 'm159: sondas verdes';
END $$;

COMMIT;
