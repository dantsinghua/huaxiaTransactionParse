from pathlib import Path
import sys
from PIL import Image, ImageDraw, ImageFont
img=Image.new('RGBA',(256,256),(0,0,0,0))
draw=ImageDraw.Draw(img)
draw.rounded_rectangle((6,6,250,250),radius=53,fill=(87,58,137,255))
draw.rounded_rectangle((14,14,242,242),radius=47,outline=(126,94,171,255),width=2)
face=ImageFont.truetype('/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',168,index=2)
draw.text((128,124),'华',font=face,anchor='mm',fill='white',stroke_width=0)
img.save(Path(sys.argv[1]),sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])
