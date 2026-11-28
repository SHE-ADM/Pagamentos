import { describe, it, expect } from 'vitest';
import { splitAttachmentNames } from './attachmentNames';

describe('splitAttachmentNames', () => {
  it('separa pelo mesmo separador que o leitor grava', () => {
    expect(splitAttachmentNames('boleto.pdf | nota_1.pdf|foto.png'))
      .toEqual(['boleto.pdf', 'nota_1.pdf', 'foto.png']);
  });

  it('um anexo só', () => {
    expect(splitAttachmentNames('boleto.pdf')).toEqual(['boleto.pdf']);
  });

  it.each([null, undefined, '', '  ', ' | '])('sem anexo (%j) devolve lista vazia', (value) => {
    expect(splitAttachmentNames(value)).toEqual([]);
  });
});
