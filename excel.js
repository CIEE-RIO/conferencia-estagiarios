const xlsxType = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
const spreadsheetNamespace = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main';
const relationshipNamespace = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships';
const packageRelationshipNamespace = 'http://schemas.openxmlformats.org/package/2006/relationships';
const xmlHeader = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>';

function xmlText(value) {
  return String(value ?? '').slice(0, 32767)
    .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\ud800-\udfff\ufffe\uffff]/gu, '')
    .replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&apos;' })[char]);
}

function reportSheets(result) {
  const cpfText = cpf => cpf.replace(/^(\d{3})(\d{3})(\d{3})(\d{2})$/, '$1.$2.$3-$4');
  const sorted = values => [...values].sort();
  const backoffice = cpf => result.ciee.records.get(cpf) ?? {};
  const airtable = cpf => result.airtable.records.get(cpf) ?? {};
  const common = sorted(result.ciee.counts.keys()).filter(cpf => result.airtable.counts.has(cpf));
  const duplicated = [
    [result.ciee, 'Backoffice CIEE', 'NOME_SOCIAL', 'RAZAO_SOCIAL'],
    [result.airtable, 'Airtable', 'Nome Completo da(o) Estagiária(o)', 'Empresa'],
  ].flatMap(([source, name, person, company]) => sorted(source.duplicates).map(cpf => [
    cpfText(cpf), name, source.records.get(cpf)?.[person], source.records.get(cpf)?.[company], source.counts.get(cpf),
  ]));

  return [
    {
      name: 'Resumo', columns: ['Indicador', 'Quantidade'], widths: [48, 16], rows: [
        ['Presentes nos dois sistemas', result.both],
        ['Somente no Backoffice', result.onlyCiee.length],
        ['Somente no Airtable', result.onlyAirtable.length],
        ['CPFs repetidos no Backoffice', result.ciee.duplicates.length],
        ['CPFs repetidos no Airtable', result.airtable.duplicates.length],
        ['Linhas com CPF vazio ou inválido no Backoffice', result.ciee.pending],
        ['Linhas com CPF vazio ou inválido no Airtable', result.airtable.pending],
        ['RJ + Autonomos', result.excludedByUf.length],
        ['Linhas sem UF identificada no Airtable', result.unknownUf],
      ],
    },
    {
      name: 'Em comum',
      columns: ['CPF', 'Nome no Backoffice', 'Nome no Airtable', 'Empresa no Backoffice', 'Empresa no Airtable'],
      widths: [20, 38, 38, 40, 40],
      rows: common.map(cpf => [
        cpfText(cpf), backoffice(cpf).NOME_SOCIAL, airtable(cpf)['Nome Completo da(o) Estagiária(o)'],
        backoffice(cpf).RAZAO_SOCIAL, airtable(cpf).Empresa,
      ]),
    },
    {
      name: 'Só Backoffice', columns: ['CPF', 'Nome', 'Empresa', 'Número do contrato'], widths: [20, 38, 42, 22],
      rows: sorted(result.onlyCiee).map(cpf => [
        cpfText(cpf), backoffice(cpf).NOME_SOCIAL, backoffice(cpf).RAZAO_SOCIAL, backoffice(cpf).CONTRATO_EMPRESA,
      ]),
    },
    {
      name: 'Só Airtable', columns: ['CPF', 'Nome', 'Empresa', 'Cliente', 'Cidade da empresa'], widths: [20, 38, 42, 36, 28],
      rows: sorted(result.onlyAirtable).map(cpf => [
        cpfText(cpf), airtable(cpf)['Nome Completo da(o) Estagiária(o)'], airtable(cpf).Empresa,
        airtable(cpf)['Cliente (from Empresa)'], airtable(cpf)['Cidade (from Cidade) (from empresas)'],
      ]),
    },
    {
      name: 'Duplicados', columns: ['CPF', 'Sistema', 'Nome', 'Empresa', 'Ocorrências'], widths: [20, 22, 38, 42, 17],
      rows: duplicated,
    },
    {
      name: 'RJ + Autonomos', columns: ['CPF', 'Nome', 'Empresa', 'Cliente', 'Cidade da empresa', 'UF'],
      widths: [20, 38, 42, 36, 32, 9],
      rows: result.excludedByUf.map(({ row, state }) => {
        const cpf = row['CPF do estag'];
        return [cpfText(normalizeCpf(cpf) ?? cpf), row['Nome Completo da(o) Estagiária(o)'],
          row.Empresa, row['Cliente (from Empresa)'], row[cityField], state];
      }),
    },
  ];
}

function spreadsheetSheet(sheet) {
  const lastColumn = String.fromCharCode(64 + sheet.columns.length);
  const width = sheet.widths.map((value, index) =>
    '<col min="' + (index + 1) + '" max="' + (index + 1) + '" width="' + value + '" customWidth="1"/>').join('');
  const data = [sheet.columns, ...sheet.rows].map((values, index) => {
    const row = index + 1;
    const style = index === 0 ? 1 : (index % 2 ? 2 : 0);
    const cells = values.map((value, column) => {
      const ref = String.fromCharCode(65 + column) + row;
      const attr = ' r="' + ref + '" s="' + style + '"';
      if (typeof value === 'number') return '<c' + attr + '><v>' + value + '</v></c>';
      return '<c' + attr + ' t="inlineStr"><is><t xml:space="preserve">' + xmlText(value) + '</t></is></c>';
    }).join('');
    return '<row r="' + row + '"' + (row === 1 ? ' ht="23" customHeight="1"' : '') + '>' + cells + '</row>';
  }).join('');
  return xmlHeader + '<worksheet xmlns="' + spreadsheetNamespace + '">' +
    '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>' +
    '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/></sheetView></sheetViews><cols>' + width + '</cols>' +
    '<sheetData>' + data + '</sheetData><autoFilter ref="A1:' + lastColumn + (sheet.rows.length + 1) + '"/></worksheet>';
}

function spreadsheetStyles() {
  return xmlHeader + '<styleSheet xmlns="' + spreadsheetNamespace + '">' +
    '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/>' +
    '<color rgb="FFFFFFFF"/><name val="Calibri"/></font></fonts>' +
    '<fills count="4"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>' +
    '<fill><patternFill patternType="solid"><fgColor rgb="FF102B50"/><bgColor indexed="64"/></patternFill></fill>' +
    '<fill><patternFill patternType="solid"><fgColor rgb="FFF0F6FF"/><bgColor indexed="64"/></patternFill></fill></fills>' +
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>' +
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>' +
    '<cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>' +
    '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1">' +
    '<alignment vertical="center"/></xf><xf numFmtId="0" fontId="0" fillId="3" borderId="0" xfId="0" applyFill="1"/></cellXfs>' +
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>';
}

function officeRelationship(number, type, file) {
  return '<Relationship Id="rId' + number + '" Type="' + relationshipNamespace + '/' + type + '" Target="' + file + '"/>';
}

function packSpreadsheet(files) {
  // XLSX usa um ZIP. As entradas sem compressão mantêm o processamento no navegador.
  const encoder = new TextEncoder();
  const entries = [];
  const directory = [];
  const crcTable = Array.from({ length: 256 }, (_, initial) => {
    let value = initial;
    for (let bit = 0; bit < 8; bit++) value = (value >>> 1) ^ ((value & 1) ? 0xedb88320 : 0);
    return value;
  });
  let offset = 0;
  let directorySize = 0;

  for (const [path, xml] of files) {
    const name = encoder.encode(path);
    const content = encoder.encode(xml);
    let crc = 0xffffffff;
    for (const byte of content) crc = (crc >>> 8) ^ crcTable[(crc ^ byte) & 255];
    crc = (crc ^ 0xffffffff) >>> 0;

    const local = new Uint8Array(30 + name.length);
    const localHeader = new DataView(local.buffer);
    localHeader.setUint32(0, 0x04034b50, true);
    localHeader.setUint16(4, 20, true);
    localHeader.setUint16(12, 33, true);
    localHeader.setUint32(14, crc, true);
    localHeader.setUint32(18, content.length, true);
    localHeader.setUint32(22, content.length, true);
    localHeader.setUint16(26, name.length, true);
    local.set(name, 30);

    const entry = new Uint8Array(46 + name.length);
    const header = new DataView(entry.buffer);
    header.setUint32(0, 0x02014b50, true);
    header.setUint16(4, 20, true);
    header.setUint16(6, 20, true);
    header.setUint16(14, 33, true);
    header.setUint32(16, crc, true);
    header.setUint32(20, content.length, true);
    header.setUint32(24, content.length, true);
    header.setUint16(28, name.length, true);
    header.setUint32(42, offset, true);
    entry.set(name, 46);

    entries.push(local, content);
    directory.push(entry);
    directorySize += entry.length;
    offset += local.length + content.length;
  }

  if (offset + directorySize > 0xffffffff) throw Error('O relatório excede o tamanho suportado.');
  const end = new Uint8Array(22);
  const footer = new DataView(end.buffer);
  footer.setUint32(0, 0x06054b50, true);
  footer.setUint16(8, files.length, true);
  footer.setUint16(10, files.length, true);
  footer.setUint32(12, directorySize, true);
  footer.setUint32(16, offset, true);
  return new Blob([...entries, ...directory, end], { type: xlsxType });
}

function conferenceWorkbook(result) {
  const sheets = reportSheets(result);
  if (sheets.some(sheet => sheet.rows.length >= 1048576)) throw Error('O relatório excede o limite de linhas do Excel.');
  const excelContent = 'application/vnd.openxmlformats-officedocument.spreadsheetml.';
  const override = (file, type) => '<Override PartName="/xl/' + file + '" ContentType="' + excelContent + type + '+xml"/>';
  const relationships = children => xmlHeader + '<Relationships xmlns="' + packageRelationshipNamespace + '">' + children + '</Relationships>';
  const sheetFile = index => 'worksheets/sheet' + (index + 1) + '.xml';
  return packSpreadsheet([
    ['[Content_Types].xml', xmlHeader + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>' +
      '<Default Extension="xml" ContentType="application/xml"/>' +
      override('workbook.xml', 'sheet.main') + override('styles.xml', 'styles') +
      sheets.map((_, index) => override(sheetFile(index), 'worksheet')).join('') + '</Types>'],
    ['_rels/.rels', relationships(officeRelationship(1, 'officeDocument', 'xl/workbook.xml'))],
    ['xl/workbook.xml', xmlHeader + '<workbook xmlns="' + spreadsheetNamespace + '" xmlns:r="' + relationshipNamespace + '"><sheets>' +
      sheets.map((sheet, index) => '<sheet name="' + xmlText(sheet.name) + '" sheetId="' + (index + 1) + '" r:id="rId' + (index + 1) + '"/>').join('') +
      '</sheets></workbook>'],
    ['xl/_rels/workbook.xml.rels', relationships(sheets.map((_, index) => officeRelationship(index + 1, 'worksheet', sheetFile(index))).join('') +
      officeRelationship(sheets.length + 1, 'styles', 'styles.xml'))],
    ['xl/styles.xml', spreadsheetStyles()],
    ...sheets.map((sheet, index) => ['xl/' + sheetFile(index), spreadsheetSheet(sheet)]),
  ]);
}

function downloadConferenceWorkbook(result) {
  const download = document.createElement('a');
  const url = URL.createObjectURL(conferenceWorkbook(result));
  download.href = url;
  const today = new Date().toLocaleDateString('sv-SE');
  download.download = 'Conferencia_Estagiarios_RJ_Autonomos_' + today + '.xlsx';
  document.body.append(download);
  download.click();
  download.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
