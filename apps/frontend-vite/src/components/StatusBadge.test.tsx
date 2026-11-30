import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import StatusBadge from './StatusBadge';

describe('StatusBadge', () => {
  it('renderiza o valor recebido', () => {
    render(<StatusBadge value="extraído" />);
    expect(screen.getByText('extraído')).toBeInTheDocument();
  });

  it('exibe travessão quando o valor é nulo', () => {
    render(<StatusBadge value={null} />);
    expect(screen.getByText('—')).toBeInTheDocument();
  });

  it('valor não mapeado recebe badge neutro (sem ícone nem ponto)', () => {
    // Ex.: keyword de assunto ("nota fiscal", "transporte") — preservada como badge.
    const { container } = render(<StatusBadge value="nota fiscal" />);
    expect(screen.getByText('nota fiscal')).toBeInTheDocument();
    expect(container.querySelector('svg')).toBeNull();
    expect(container.querySelector('span.rounded-full')).toBeNull();
  });

  it('status recebe ponto colorido à esquerda (sem ícone)', () => {
    const { container } = render(<StatusBadge value="pendente" />);
    expect(screen.getByText('pendente')).toBeInTheDocument();
    // ponto = span arredondado com bg-current; nenhum ícone svg
    expect(container.querySelector('span.rounded-full')).not.toBeNull();
    expect(container.querySelector('svg')).toBeNull();
  });

  it('tipo de documento recebe ícone de documento', () => {
    const { container } = render(<StatusBadge value="boleto" />);
    expect(screen.getByText('boleto')).toBeInTheDocument();
    expect(container.querySelector('svg')).not.toBeNull();
  });

  it('origem da extração usa variante teal com ícone de origem e rótulo pt-BR', () => {
    const { container } = render(<StatusBadge value="email_body" />);
    expect(screen.getByText('corpo email')).toBeInTheDocument();
    const badge = screen.getByText('corpo email');
    expect(badge.className).toContain('text-status-source-fg');
    expect(container.querySelector('svg')).not.toBeNull();
  });

  it('origem "image_vision" usa variante teal e rótulo "imagem anexada"', () => {
    const { container } = render(<StatusBadge value="image_vision" />);
    const badge = screen.getByText('imagem anexada');
    expect(badge).toBeInTheDocument();
    expect(badge.className).toContain('text-status-source-fg');
    expect(container.querySelector('svg')).not.toBeNull();
  });

  it('mapeia "vencido" para a variante vermelha', () => {
    render(<StatusBadge value="vencido" />);
    expect(screen.getByText('vencido').className).toContain('text-status-error-fg');
  });

  it('mapeia "pago" para a variante esmeralda', () => {
    render(<StatusBadge value="pago" />);
    expect(screen.getByText('pago').className).toContain('text-status-success-fg');
  });

  it('mapeia "recebido" (conta via corpo) para verde — igual a "extraído"', () => {
    render(<StatusBadge value="recebido" />);
    expect(screen.getByText('recebido').className).toContain('text-status-success-fg');
  });

  it('pendente, ignorado e duplicidade usam o mesmo cinza (slate/neutral)', () => {
    for (const v of ['pendente', 'ignorado', 'duplicidade']) {
      const { unmount } = render(<StatusBadge value={v} />);
      expect(screen.getByText(v).className).toContain('text-status-neutral-fg');
      unmount();
    }
  });

  it('mapeia "erro_api" para vermelho sólido (distinto do erro comum)', () => {
    render(<StatusBadge value="erro_api" />);
    const badge = screen.getByText('erro_api');
    // vermelho sólido: fundo cheio + texto branco — destaca de extracao_falhou (red suave)
    expect(badge.className).toContain('bg-status-error-solid');
    expect(badge.className).toContain('text-white');
  });

  it('"extracao_falhou" usa vermelho suave — diferente do erro_api sólido', () => {
    render(<StatusBadge value="extracao_falhou" />);
    const badge = screen.getByText('extracao_falhou');
    expect(badge.className).toContain('text-status-error-fg');
    expect(badge.className).not.toContain('bg-status-error-solid');
  });

  it('"pagavel_descartado" usa âmbar — nunca o cinza neutro de estado benigno', () => {
    // Alerta de pagável possivelmente perdido (dead-man switch): exige conferência humana.
    // Sem a entrada no mapa ele cairia no fallback neutral, indistinguível de um estado ok.
    render(<StatusBadge value="pagavel_descartado" />);
    const badge = screen.getByText('pagavel_descartado');
    expect(badge.className).toContain('text-status-warning-fg');
    expect(badge.className).not.toContain('text-status-neutral-fg');
  });

  it('"guia_suspeita" usa vermelho sólido — suspeita de fraude não pode parecer estado benigno', () => {
    render(<StatusBadge value="guia_suspeita" />);
    const badge = screen.getByText('guia_suspeita');
    expect(badge.className).toContain('bg-status-error-solid');
    expect(badge.className).toContain('text-white');
  });
});
