-- =============================================================
-- 158_classificacao_por_valor.sql
-- Plano de contas e centro de custo pela conta de MESMO VALOR (fornecedores marcados).
--
-- Projeto: pagamentos | Data: 2026-11-30
--
-- POR QUE EXISTE
--   As contas mensais de "RICARDO SANTOS" (sk 1204) repetem valor e classificacao, mas a conta
--   nova herdava o PADRAO DO CADASTRO, que muda a cada edicao manual (write-back). Entre 11/09 e
--   30/11 o padrao ficou num plano que nao servia a maioria, e 6 contas foram corrigidas a mao.
--
-- REGRA (decisao do usuario), so na INCLUSAO, por e-mail ou manual:
--   copia o par (centro, plano) da conta do mesmo fornecedor, com o MESMO valor, criada por
--   ultimo, nao cancelada e classificada; sem referencia (ou sem valor), grava 0/0. Sobrepoe o
--   que o chamador enviar. UPDATE nao e afetado. Contas existentes nao sao alteradas.
--
-- Vive no banco para haver UMA copia da regra: o leitor (Python) e a Next API gravam na mesma
-- tabela. A regra e' EXCLUSIVA do sk 1204 (decisao do usuario): nao marcar outro fornecedor.
--
-- ⚠️ No UPSERT do leitor (reprocessamento) o BEFORE INSERT tambem vale para a linha EXCLUDED.
--
-- Reexecutavel. ⚠️ Reaplicada DEPOIS da 159, volta a funcao antiga: reaplique a 159 em seguida.
-- =============================================================

BEGIN;

CREATE TEMP TABLE _m158_antes ON COMMIT DROP AS
SELECT id, cost_center_id, chart_account_id, status_id, amount
FROM   public.financial_account_control;

-- A marca so nasce JUNTO com a coluna: reexecutar a migration nao religa a de um fornecedor
-- desligado de proposito.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                 WHERE table_schema = 'public' AND table_name = 'supplier'
                   AND column_name = 'classification_by_amount') THEN
    ALTER TABLE public.supplier
      ADD COLUMN classification_by_amount BOOLEAN NOT NULL DEFAULT false;

    UPDATE public.supplier
    SET    classification_by_amount = true
    WHERE  sk_supplier = 1204
      AND  legal_name = 'RICARDO SANTOS';
  END IF;
END $$;

COMMENT ON COLUMN public.supplier.classification_by_amount IS
  'Na inclusao de conta, plano e centro vem da conta de mesmo valor criada por ultimo; sem referencia, 0/0 (migration 158).';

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

REVOKE EXECUTE ON FUNCTION public.fn_set_classification_by_amount() FROM PUBLIC, anon;

DROP TRIGGER IF EXISTS trg_fac_classification_by_amount ON public.financial_account_control;
CREATE TRIGGER trg_fac_classification_by_amount
  BEFORE INSERT ON public.financial_account_control
  FOR EACH ROW EXECUTE FUNCTION public.fn_set_classification_by_amount();

-- ── Sondas ───────────────────────────────────────────────────────────────────
DO $$
DECLARE
  c_flagged CONSTANT BIGINT := 1204;
  c_other   CONSTANT BIGINT := 1262;
  c_amount  CONSTANT NUMERIC(15,2) := 987654.32;   -- valor inexistente na base
  v_old     BIGINT;
  v_new     BIGINT;
  v_id      BIGINT;
  v_cc      INTEGER;
  v_ca      INTEGER;
  v_n       BIGINT;
BEGIN
  SELECT count(*) INTO v_n FROM public.supplier WHERE sk_supplier = c_flagged AND classification_by_amount;
  IF v_n = 0 THEN
    RAISE NOTICE 'm158: fornecedor % ausente ou sem a marca — sondas de comportamento puladas', c_flagged;
    RETURN;
  END IF;

  -- P0: o valor de sonda nao existe (senao as sondas nao provariam nada).
  IF EXISTS (SELECT 1 FROM public.financial_account_control WHERE amount = c_amount) THEN
    RAISE EXCEPTION 'P0: o valor de sonda ja existe na base';
  END IF;

  BEGIN  -- subtransacao DESFEITA ao final
    -- P1: sem referencia, o que o chamador enviar vira 0/0.
    INSERT INTO public.financial_account_control (sk_supplier, amount, cost_center_id, chart_account_id, due_date)
    VALUES (c_flagged, c_amount, 5, 634, CURRENT_DATE)
    RETURNING id, cost_center_id, chart_account_id INTO v_old, v_cc, v_ca;
    IF (v_cc, v_ca) IS DISTINCT FROM (0, 0) THEN
      RAISE EXCEPTION 'P1: valor novo ficou %/% (esperado 0/0)', v_cc, v_ca;
    END IF;

    -- P2: UPDATE nao dispara a regra.
    UPDATE public.financial_account_control
    SET cost_center_id = 5, chart_account_id = 459, created_at = now() - interval '2 days'
    WHERE id = v_old
    RETURNING chart_account_id INTO v_ca;
    IF v_ca <> 459 THEN
      RAISE EXCEPTION 'P2: a regra alterou um UPDATE (%)', v_ca;
    END IF;

    -- P3: copia a referencia de mesmo valor, sobrepondo o enviado.
    INSERT INTO public.financial_account_control (sk_supplier, amount, cost_center_id, chart_account_id, due_date)
    VALUES (c_flagged, c_amount, 5, 634, CURRENT_DATE)
    RETURNING id, cost_center_id, chart_account_id INTO v_new, v_cc, v_ca;
    IF (v_cc, v_ca) IS DISTINCT FROM (5, 459) THEN
      RAISE EXCEPTION 'P3: esperado 5/459, veio %/%', v_cc, v_ca;
    END IF;

    -- P4: entre duas referencias vence a criada por ultimo.
    UPDATE public.financial_account_control
    SET chart_account_id = 636, created_at = now() - interval '1 day' WHERE id = v_new;
    INSERT INTO public.financial_account_control (sk_supplier, amount, due_date)
    VALUES (c_flagged, c_amount, CURRENT_DATE)
    RETURNING id, chart_account_id INTO v_id, v_ca;
    IF v_ca <> 636 THEN
      RAISE EXCEPTION 'P4: esperado o mais recente (636), veio %', v_ca;
    END IF;

    -- P5: referencia cancelada e ignorada (a nova de P4 sai tambem, para sobrar so a antiga).
    UPDATE public.financial_account_control SET status_id = 9 WHERE id IN (v_new, v_id);
    INSERT INTO public.financial_account_control (sk_supplier, amount, due_date)
    VALUES (c_flagged, c_amount, CURRENT_DATE)
    RETURNING chart_account_id INTO v_ca;
    IF v_ca <> 459 THEN
      RAISE EXCEPTION 'P5: cancelada serviu de referencia (%)', v_ca;
    END IF;

    -- P6: sem valor => 0/0.
    INSERT INTO public.financial_account_control (sk_supplier, cost_center_id, chart_account_id, due_date)
    VALUES (c_flagged, 5, 634, CURRENT_DATE)
    RETURNING cost_center_id, chart_account_id INTO v_cc, v_ca;
    IF (v_cc, v_ca) IS DISTINCT FROM (0, 0) THEN
      RAISE EXCEPTION 'P6: sem valor ficou %/%', v_cc, v_ca;
    END IF;

    -- P7: fornecedor nao marcado mantem o que enviou, mesmo com valor ja visto.
    INSERT INTO public.financial_account_control (sk_supplier, amount, cost_center_id, chart_account_id, due_date)
    VALUES (c_other, c_amount, 14, 116, CURRENT_DATE)
    RETURNING cost_center_id, chart_account_id INTO v_cc, v_ca;
    IF (v_cc, v_ca) IS DISTINCT FROM (14, 116) THEN
      RAISE EXCEPTION 'P7: fornecedor comum alterado para %/%', v_cc, v_ca;
    END IF;

    RAISE EXCEPTION USING ERRCODE = 'P0099', MESSAGE = 'desfazer sondas';
  EXCEPTION
    WHEN SQLSTATE 'P0099' THEN NULL;
  END;

  -- P8: nenhuma conta existente mudou e nenhuma linha de sonda sobrou.
  SELECT count(*) INTO v_n
  FROM   _m158_antes a
  FULL   JOIN public.financial_account_control f ON f.id = a.id
  WHERE  a.id IS NULL OR f.id IS NULL
     OR  (a.cost_center_id, a.chart_account_id, a.status_id, a.amount)
         IS DISTINCT FROM (f.cost_center_id, f.chart_account_id, f.status_id, f.amount);
  IF v_n <> 0 THEN
    RAISE EXCEPTION 'P8: % conta(s) diferente(s) do estado inicial', v_n;
  END IF;

  RAISE NOTICE 'm158: sondas verdes';
END $$;

COMMIT;
