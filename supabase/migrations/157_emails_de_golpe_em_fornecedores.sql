-- =============================================================
-- 157_emails_de_golpe_em_fornecedores.sql
-- Curadoria de dados (sem DDL): remove dos cadastros os e-mails de remetentes de boletos falsos.
--
-- Projeto: pagamentos | Data: 2026-11-30
--
-- POR QUE EXISTE (medicao somente leitura de 2026-11-30):
--   A RPC de fornecedor anexa o e-mail do remetente ao cadastro que resolve. Guias DAS falsas
--   (boleto de banco no lugar da arrecadacao) resolveram a "Receita Federal" pelo CNPJ impresso
--   no PDF, e os cadastros 1120 e 1184 passaram a guardar 8 enderecos de terceiros. Um deles
--   tambem entrou na Telefonica (1231), por uma fatura falsa da Vivo com boleto de banco
--   (conta 233). Mantidos, um novo e-mail desses remetentes casaria o cadastro pelo endereco.
--   Todos os e-mails recebidos desses 8 enderecos sao essas cobrancas (9 no total).
--
-- A coluna que casa vira NULL; nenhuma outra coluna muda. O audit_log guarda o valor anterior.
-- Reexecucao (ou base sem esses enderecos) = 0 linhas e sondas verdes.
-- =============================================================

BEGIN;

CREATE TEMP TABLE _m157_alvo (sk_supplier BIGINT, endereco TEXT) ON COMMIT DROP;
INSERT INTO _m157_alvo VALUES
  (1120, 'contabilidade807017@contabil2.contabilidadeonlinemailbhg.site'),
  (1120, 'documento@assinar1.eyecaredental.com'),
  (1120, 'contabilidade692016@vmi3322226.contaboserver.net'),
  (1120, 'ericasouza@tiendabnz.com'),
  (1184, 'alxx140521988@revitdev.com'),
  (1184, 'joycesaud@todeschiniuberlandia.com'),
  (1184, 'info@alforantours.com'),
  (1184, 'contabil.janainaa@pag17.impostodigital.com'),
  (1231, 'alxx140521988@revitdev.com');

-- Retrato dos cadastros atingidos, com a lista dos e-mails que DEVEM sobrar.
CREATE TEMP TABLE _m157_antes ON COMMIT DROP AS
SELECT s.sk_supplier,
       to_jsonb(s) - 'email' - 'email2' - 'email3' - 'email4' - 'updated_at' - 'updated_by' AS resto,
       ARRAY(SELECT v.e
             FROM   unnest(ARRAY[s.email, s.email2, s.email3, s.email4]) WITH ORDINALITY AS v(e, i)
             WHERE  v.e IS NOT NULL
               AND  NOT EXISTS (SELECT 1 FROM _m157_alvo a
                                WHERE a.sk_supplier = s.sk_supplier
                                  AND a.endereco = lower(btrim(v.e)))
             ORDER  BY v.i) AS mantidos
FROM   public.supplier s
WHERE  s.sk_supplier IN (SELECT sk_supplier FROM _m157_alvo);

UPDATE public.supplier s
SET    email  = CASE WHEN EXISTS (SELECT 1 FROM _m157_alvo a WHERE a.sk_supplier = s.sk_supplier
                                    AND a.endereco = lower(btrim(s.email)))  THEN NULL ELSE s.email  END,
       email2 = CASE WHEN EXISTS (SELECT 1 FROM _m157_alvo a WHERE a.sk_supplier = s.sk_supplier
                                    AND a.endereco = lower(btrim(s.email2))) THEN NULL ELSE s.email2 END,
       email3 = CASE WHEN EXISTS (SELECT 1 FROM _m157_alvo a WHERE a.sk_supplier = s.sk_supplier
                                    AND a.endereco = lower(btrim(s.email3))) THEN NULL ELSE s.email3 END,
       email4 = CASE WHEN EXISTS (SELECT 1 FROM _m157_alvo a WHERE a.sk_supplier = s.sk_supplier
                                    AND a.endereco = lower(btrim(s.email4))) THEN NULL ELSE s.email4 END
WHERE  EXISTS (SELECT 1 FROM _m157_alvo a
               WHERE a.sk_supplier = s.sk_supplier
                 AND a.endereco IN (lower(btrim(s.email)),  lower(btrim(s.email2)),
                                    lower(btrim(s.email3)), lower(btrim(s.email4))));

DO $$
DECLARE
  v_n BIGINT;
BEGIN
  -- P1: nenhum dos enderecos sobra em cadastro NENHUM (inclusive um nao previsto acima).
  SELECT count(*) INTO v_n
  FROM   public.supplier s
  CROSS  JOIN LATERAL unnest(ARRAY[s.email, s.email2, s.email3, s.email4]) AS v(e)
  WHERE  lower(btrim(v.e)) IN (SELECT endereco FROM _m157_alvo);
  IF v_n <> 0 THEN
    RAISE EXCEPTION 'P1: % ocorrencia(s) dos enderecos ainda em cadastro', v_n;
  END IF;

  -- P2: os demais e-mails dos cadastros atingidos seguem identicos e na mesma ordem.
  SELECT count(*) INTO v_n
  FROM   _m157_antes b
  JOIN   public.supplier s ON s.sk_supplier = b.sk_supplier
  WHERE  array_remove(ARRAY[s.email, s.email2, s.email3, s.email4]::TEXT[], NULL)
         IS DISTINCT FROM b.mantidos::TEXT[];
  IF v_n <> 0 THEN
    RAISE EXCEPTION 'P2: % cadastro(s) perderam ou mudaram outro e-mail', v_n;
  END IF;

  -- P3: nenhuma outra coluna mudou (nome, CNPJ, classificacao, contatos).
  SELECT count(*) INTO v_n
  FROM   _m157_antes b
  JOIN   public.supplier s ON s.sk_supplier = b.sk_supplier
  WHERE  to_jsonb(s) - 'email' - 'email2' - 'email3' - 'email4' - 'updated_at' - 'updated_by'
         IS DISTINCT FROM b.resto;
  IF v_n <> 0 THEN
    RAISE EXCEPTION 'P3: % cadastro(s) com coluna alterada alem dos e-mails', v_n;
  END IF;

  RAISE NOTICE 'm157: sondas verdes em % cadastro(s)', (SELECT count(*) FROM _m157_antes);
END $$;

COMMIT;
