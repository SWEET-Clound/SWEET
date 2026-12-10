from pathlib import Path
import re
from PIL import Image, ImageDraw, ImageFont
from docx import Document
from docx.shared import Inches, Pt, RGBColor
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT

ROOT = Path(__file__).parent
SRC = Path('D:/APP date/python/qll_chat/docs/features/打电话demo对比.md')
OUT = SRC.with_suffix('.docx')
text = SRC.read_text(encoding='utf-8')
FONT = 'C:/Windows/Fonts/msyh.ttc'

def diagram(code, n):
    labels = dict(re.findall(r'(\w+)\["([^"]+)"\]', code))
    labels.update(dict(re.findall(r'(\w+)\{"([^"]+)"\}', code)))
    font = ImageFont.truetype(FONT, 30)
    small = ImageFont.truetype(FONT, 25)
    branch = 'INTENT' in labels
    w, h = (1500, 900) if branch else (980, len(labels)*107+20)
    im = Image.new('RGB', (w,h), 'white')
    d = ImageDraw.Draw(im)
    def box(cx,cy,label,bw=850,bh=68):
        d.rounded_rectangle((cx-bw/2,cy-bh/2,cx+bw/2,cy+bh/2),radius=12,fill='#EDF3F8',outline='#708698',width=2)
        d.text((cx,cy),label,font=font,fill='#152B3C',anchor='mm')
    def arrow(a,b):
        d.line([a,b],fill='#708698',width=3)
        x,y=b
        d.polygon([(x,y),(x-8,y-14),(x+8,y-14)],fill='#708698')
    if not branch:
        for i,label in enumerate(labels.values()):
            y=47+i*107
            box(w/2,y,label)
            if i: arrow((w/2,y-73),(w/2,y-36))
    else:
        for key,y in [('INPUT',55),('ROUTER',170),('MODEL',285),('INTENT',400)]:
            box(750,y,labels[key],850)
            if y>55: arrow((750,y-80),(750,y-36))
        xs=[190,565,940,1315]
        keys=['CONSULT','BOOK','REPAIR','CLARIFY']
        tags=['产品咨询','预约办理','售后报修','意图不清晰']
        for x,key,tag in zip(xs,keys,tags):
            d.line([(750,435),(750,480),(x,480),(x,550)],fill='#708698',width=3)
            arrow((x,520),(x,550))
            d.text((x,515),tag,font=small,anchor='mm',fill='#3A5265')
            box(x,590,labels[key],340,74)
        box(640,790,labels['RESULT'],1100,80)
        for x in xs[:3]:
            d.line([(x,628),(x,695),(640,695)],fill='#708698',width=3)
        arrow((640,695),(640,748))
        d.line([(1315,628),(1315,850),(1450,850),(1450,55),(1177,55)],fill='#708698',width=3)
        d.polygon([(1177,55),(1191,47),(1191,63)],fill='#708698')
    path=ROOT/f'diagram-{n}.png'
    im.save(path)
    return path, w, h

doc=Document()
sec=doc.sections[0]
sec.page_width=Inches(8.27); sec.page_height=Inches(11.69)
sec.top_margin=sec.bottom_margin=Inches(.7)
sec.left_margin=sec.right_margin=Inches(.65)
for name in ['Normal','Title','Heading 1','Heading 2','Heading 3','List Bullet','List Bullet 2']:
    st=doc.styles[name]
    st.font.name='Microsoft YaHei'
    st.element.get_or_add_rPr().rFonts.set(qn('w:eastAsia'),'Microsoft YaHei')
    st.font.color.rgb=RGBColor(0,0,0)
    st.font.size=Pt(10.5)
    st.paragraph_format.space_after=Pt(6)
    st.paragraph_format.line_spacing=1.2
for name,size in [('Title',21),('Heading 1',16),('Heading 2',12.5),('Heading 3',11)]:
    doc.styles[name].font.size=Pt(size)
    doc.styles[name].font.bold=True
    doc.styles[name].paragraph_format.space_before=Pt(12 if name!='Title' else 0)
    doc.styles[name].paragraph_format.keep_with_next=True

def inline(p,s):
    for token in re.split(r'(\[[^\]]+\]\(https?://[^)]+\)|\*\*.*?\*\*|`[^`]+`)',s):
        m=re.fullmatch(r'\[([^\]]+)\]\((https?://[^)]+)\)',token)
        if m:
            link=OxmlElement('w:hyperlink')
            rid=p.part.relate_to(m[2],'http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink',is_external=True)
            link.set(qn('r:id'),rid)
            r=OxmlElement('w:r'); pr=OxmlElement('w:rPr'); col=OxmlElement('w:color'); col.set(qn('w:val'),'24577A'); pr.append(col); r.append(pr)
            t=OxmlElement('w:t'); t.text=m[1]; r.append(t); link.append(r); p._p.append(link)
        else:
            r=p.add_run(token.strip('*') if token.startswith('**') else token.strip('`') if token.startswith('`') else token)
            if token.startswith('**'):r.bold=True
            if token.startswith('`'):r.font.name='Consolas';r.font.size=Pt(9)

def table(rows):
    if doc.paragraphs:
        doc.paragraphs[-1].paragraph_format.keep_with_next=True
    cols=len(rows[0]); t=doc.add_table(rows=0,cols=cols); t.autofit=False
    widths=([1.05,1.95,2.1,1.85] if cols==4 and rows[0][0]=='环节' else [1.8,1.45,1.45,2.25] if cols==4 else [2.7,2.125,2.125])
    for c,width in zip(t.columns,widths):c.width=Inches(width)
    pr=t._tbl.tblPr
    borders=OxmlElement('w:tblBorders')
    for edge in ['top','left','bottom','right','insideH','insideV']:
        b=OxmlElement('w:'+edge);b.set(qn('w:val'),'single');b.set(qn('w:sz'),'4');b.set(qn('w:color'),'D9D9D9');borders.append(b)
    pr.append(borders)
    for i,row in enumerate(rows):
        cells=t.add_row().cells
        trpr=t.rows[-1]._tr.get_or_add_trPr();trpr.append(OxmlElement('w:cantSplit'))
        if i==0:trpr.append(OxmlElement('w:tblHeader'))
        for j,(cell,value) in enumerate(zip(cells,row)):
            cell.width=Inches(widths[j]);cell.vertical_alignment=WD_CELL_VERTICAL_ALIGNMENT.CENTER
            cp=cell._tc.get_or_add_tcPr()
            margins=OxmlElement('w:tcMar')
            for side in ['top','left','bottom','right']:
                el=OxmlElement('w:'+side);el.set(qn('w:w'),'85');el.set(qn('w:type'),'dxa');margins.append(el)
            cp.append(margins)
            shade=OxmlElement('w:shd');shade.set(qn('w:fill'),'DBE6EF' if i==0 else 'F4F7F9' if i%2==0 else 'FFFFFF');cp.append(shade)
            p=cell.paragraphs[0];p.paragraph_format.space_after=Pt(2);p.paragraph_format.line_spacing=1.12
            inline(p,value)
            for r in p.runs:r.font.size=Pt(9);r.bold=i==0
            if j>0 and cols==3:p.alignment=WD_ALIGN_PARAGRAPH.CENTER
    doc.add_paragraph().paragraph_format.space_after=Pt(2)

lines=text.splitlines();i=0;n=0
while i<len(lines):
    line=lines[i]; stripped=line.strip()
    if not stripped:i+=1;continue
    if stripped=='```mermaid':
        i+=1;code=[]
        while i<len(lines) and lines[i].strip()!='```':code.append(lines[i]);i+=1
        n+=1;path,w,h=diagram('\n'.join(code),n)
        p=doc.add_paragraph();p.alignment=WD_ALIGN_PARAGRAPH.CENTER
        width=min(6.9,3.55*w/h)
        p.add_run().add_picture(str(path),width=Inches(width))
        pic=p._p.xpath('.//wp:docPr')[0];pic.set('descr',f'架构流程图 {n}，对应源文档 Mermaid 流程')
    elif stripped.startswith('|'):
        rows=[]
        while i<len(lines) and lines[i].strip().startswith('|'):
            vals=[v.strip() for v in lines[i].strip().strip('|').split('|')]
            if not all(re.fullmatch(r':?-+:?',v) for v in vals):rows.append(vals)
            i+=1
        table(rows);continue
    elif stripped.startswith('#'):
        level=len(stripped)-len(stripped.lstrip('#'));label=stripped[level:].strip()
        p=doc.add_paragraph(style='Title' if level==1 else f'Heading {level-1}')
        inline(p,label)
    elif stripped.startswith('- '):
        p=doc.add_paragraph(style='List Bullet 2' if line.startswith('  ') else 'List Bullet');inline(p,stripped[2:])
    else:
        p=doc.add_paragraph();inline(p,stripped)
    i+=1
doc.core_properties.title=text.splitlines()[0].lstrip('# ')
doc.core_properties.author=''
for root in [doc.styles.element, doc._element]:
    for border in root.xpath('.//w:pBdr'):
        border.getparent().remove(border)
doc.save(OUT)
print(str(OUT))
print(f'paragraphs={len(doc.paragraphs)} tables={len(doc.tables)} diagrams={n}')
