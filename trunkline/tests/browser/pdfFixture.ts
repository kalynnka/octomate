export function pdfFixture() {
  const objects = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Resources << /Font << /F1 5 0 R >> >> /Contents 7 0 R >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ...['Attachment preview', 'Second page'].map(text => {
      const content = `BT /F1 24 Tf 50 700 Td (${text}) Tj ET`
      return `<< /Length ${content.length} >>\nstream\n${content}\nendstream`
    }),
  ]
  let result = '%PDF-1.4\n'
  const offsets = [0]
  for (const [index, content] of objects.entries()) {
    offsets.push(result.length)
    result += `${index + 1} 0 obj\n${content}\nendobj\n`
  }
  const xref = result.length
  result += `xref\n0 ${offsets.length}\n0000000000 65535 f \n${offsets.slice(1).map(offset => `${String(offset).padStart(10, '0')} 00000 n \n`).join('')}trailer\n<< /Size ${offsets.length} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF`
  return Buffer.from(result)
}
