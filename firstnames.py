"""Common first names in Germany (German and the largest immigrant groups).

Used only to tell a person ("Melanie Pühl") from page text that looks like a name
("Alle Beiträge", "Hohe Stückzahlen"). It is never used to guess anyone's gender.
"""

_NAMES = """
aaron achim adam adrian agnes ahmed ahmet aileen alan albert albrecht aleksandra alena alessandra alessandro
alessia alex alexa alexander alexandra alexej ali alice alina aline alisa alissa alma alois amelie amina amir
amon amy ana anastasia andre andrea andreas andrei andrej andrzej aneta angela angelika angelo anika anita anja
anke anna annabell annalena anne annegret anneliese annemarie annett annette anni annika ansgar anton antonia
antonio arian ariane armin arne arnd arnold arthur artur asli astrid aurelia axel aylin ayse aysel aysegül
barbara bärbel bastian beate beatrix ben benedikt benjamin benno bernadette bernd bernhard berta bertram bettina
bianca birgit birte björn bogdan boris brigitte britta bruno burak burkhard
can carina carl carla carlo carlos carmen carola carolin caroline carsten catharina catrin cem cemal chantal
charlotte chiara chris christa christel christian christiane christina christine christoph christopher cindy
clara claudia claudio claus clemens conny constantin cora cornelia corinna cristina
dagmar damian daniel daniela danny dario darius david dawid denis deniz dennis detlef detlev diana diane dieter
dietmar dietrich dimitri dimitrios dirk dominic dominik dominika donald dora doreen doris dorothea dorothee
dragan dunja
ebru eckhard eckhart edda edeltraud edgar edith eduard egon ekaterina elena eleni elfriede elias elif elisa
elisabeth elise elke ella ellen elmar elvira emanuel emil emilia emily emine emir emma emre enrico enrique
erdal erhard eric erich erik erika erkan ernst erwin esra esther eugen eva evelin evelyn ewa
fabian fabienne fabio farid fatih fatima fatma felix ferdinand filip finn florian frank franka franz franziska
fred frederik friederike friedrich frieda fritz
gabi gabriel gabriela gabriele georg george georgios gerald gerd gerda gerhard gernot gert gertrud gerrit gesa
gilbert gisela giovanni giulia giuseppe gordon gottfried gregor greta gudrun guido günter günther gustav
hakan halil hamid hanna hannah hannelore hannes hans harald hartmut hasan hassan hatice hauke heidi heike heiko
heinrich heinz helen helena helene helga helge helmut henning henrik henry herbert hermann hilde hildegard
holger horst hubert hüseyin
ibrahim ida igor ilona ilse imke ina ines inge ingeborg ingo ingrid irene irina iris irmgard isa isabel isabell
isabella isabelle ismail ivan ivana ivo
jacqueline jakob jan jana janet janina janine janna jannik jannis jaqueline jasmin jasmina jean jens jeremy
jessica joachim jochen johann johanna johannes jonas jonathan jörg josef josefine joseph josephine jovana judith
julia julian juliane julius jürgen justin justus jutta
kai karin karina karl karla karolina karsten katarina katharina kathrin katja katrin kemal kerstin kevin kilian
kim klara klaus konrad konstantin kristin kristina kübra kurt
lara larissa lars laura lea leah leila lena leni leon leonard leonie levent lia lilli lily lina linda lisa lothar
louis luca lucas lucia ludwig luis luisa luise luka lukas
madeleine magdalena maik malte mandy manfred manuel manuela marc marcel marcus mareike maren margarete margit
margot maria marian marianne marie marina mario marion marius mark marko markus marlene marta martha martin
martina marvin mathias mathilde matteo matthias mattis max maxi maximilian maya mehmet melanie melina melissa
meike merve mia michael michaela michał michel michelle miguel mihai mike mila milan milena miriam mirko mirjam
mohamed mohammad mohammed monika moritz muhammed murat mustafa
nadine nadja natalia natalie nathalie nele nicola nicolas nicole niklas nikola nikolai nikolaus nikos nils
nina noah nora norbert norman
olaf olga oliver olivia omar onur oskar osman otto özge özlem
pascal patricia patrick paul paula pauline peggy peter petra philip philipp pia piotr
rafael rainer ralf ralph ramona raphael rebecca regina reiner reinhard reinhold rene renate rene ricarda
richard rico rita robert robin roland rolf roman romy ronald ronja ronny rosa rosemarie rüdiger rudolf ruth
sabine sabrina sandra sandro sara sarah saskia sascha sebastian selin selina semra serkan sergei sergej silke
silvia simon simone sina sinan slawomir sofia sofie sonja sophia sophie stanislaw stefan stefanie steffen
steffi stella stephan stephanie susanne svea sven svenja svetlana sylvia
tamara tanja tatjana teresa thea theo theresa thilo thomas thorsten till tim timo tina tobias tom tomasz
tommy toni torben torsten tristan tuncay
udo ulf ulla ulli ulrich ulrike ursula ute uwe
valentin valentina valeria vanessa vera verena veronika victor viktor viktoria vincent volker
walter waltraud werner wiebke wilfried wilhelm willi wolfgang
xenia
yannick yasemin yasin yusuf yvonne
zeynep zoe zoran
marco mirco lutz jörn jörg kay heiner henner wolf rouven marten ole jasper jesper malik amin karim yasmin
samira samir nils-ole ralf-peter alf arno bodo dierk eike enno falk fynn gero gunnar hagen hendrik ingolf
jost knut lennart lorenz lutz mads meik nico niko olf per reimund sönke swen tjark uli volkmar wilko
carsten-uwe kirsten maike meike svenja tabea wenke ylva anneke frauke heike inka jule kira lotte maja nadia
nadia petra-maria rabea silja smilla talea tanja-maria vivien yara
"""

FIRST_NAMES = frozenset(_NAMES.split())


def is_first_name(word: str) -> bool:
    """True if the word (or the first part of a double name like Hans-Peter) is a known first name."""
    w = (word or "").strip(".,").lower()
    if not w:
        return False
    if w in FIRST_NAMES:
        return True
    alt = w.replace("ae", "ä").replace("oe", "ö").replace("ue", "ü")
    if alt in FIRST_NAMES:
        return True
    return w.split("-")[0] in FIRST_NAMES
