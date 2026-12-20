Icon templates for the Stash Scanner
====================================

This folder holds small PNG pictures of currency icons, cropped from YOUR
stash screenshots. The scanner uses them (OpenCV template matching) to find
each currency in a screenshot, then reads the stack count with Tesseract OCR.

You normally never touch these files by hand: use the "Teach Icons" button in
the Stash Scanner tab. It lets you select an icon in a loaded screenshot,
pick which currency it is, and saves the template here.

File naming
-----------
  <currency-id>.png        first template for a currency, e.g.
                           divine.png, exalted.png, chaos.png, annul.png
  <currency-id>__2.png     extra templates for the same currency (another
  <currency-id>__3.png     screenshot, resolution, UI scale, or stack look)

<currency-id> is the poe.ninja id the app uses (shown in Teach Icons), e.g.
"divine", "exalted", "chaos", "greater-chaos-orb", "perfect-exalted-orb".
Note the double underscore before the number.

Tips
----
* Teach icons from screenshots taken at the same resolution / UI scale you
  normally use - templates do not match well across different sizes.
* Crop just the icon; avoid including much of the stack-count number.
* If a currency is misdetected, delete its PNG(s) here and teach it again.
* Detected amounts can always be corrected in the editable table.
