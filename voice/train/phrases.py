"""What gets said to Desky, and what gets said near it."""
import os
import random
import re
from pathlib import Path

# Where the recordings, renders and features live. Well outside the repo: it
# runs to gigabytes, and some of it is the inside of somebody's home.
DATA = Path(os.environ.get("DESKY_TRAIN_DATA", Path.home() / "desky-training"))

COMMANDS = """turn on the lights|turn off the lights|lights on|lights off|switch off the light|switch on the lamp
dim the lights|make it brighter|make it darker|set the brightness to fifty|set the brightness to twenty percent
make the light purple|make the room blue|change the color to red|set a warm light|make it cozy|set it to focus mode
turn on the focus mode|turn on party mode|set a chill mood|set the mood for movie night|I'm feeling romantic
set a timer for ten minutes|set a timer for five minutes|start a timer|stop the timer|cancel the timer
wake me up at seven|wake me up at six thirty|set an alarm for eight|set an alarm for tomorrow morning|stop the alarm
remind me to drink water|remind me to call mom at six|remind me in twenty minutes|remind me to take the laundry out
what's the weather|what's the weather like today|will it rain today|how hot is it outside|do I need an umbrella
what time is it|what's the date today|what day is it|what's on my calendar|what's next on my schedule
play some music|pause the music|next song|skip this song|what song is this|turn it up|turn it down|play it again
tell me a joke|tell me something interesting|who won the match|what's the score|what's the price of bitcoin
how tall is mount everest|who is the prime minister of India|what is the capital of France|how far is the moon
how do you spell necessary|translate hello to french|what's twelve times fifteen|convert ten dollars to rupees
listen|listen to me|listen up|are you there|can you hear me|wake up|do this|do that|do this for me|do it again
I need your help|help me out|I have a question|stop|be quiet|never mind|thank you|good morning|good night
show me the clock|show me the weather|change the screen|show my tasks|add milk to my list|what's the news
how are you|what can you do|explain how a transistor works|why is the sky blue|write me a haiku|read me the news
open the calendar|start the pomodoro|how long until lunch|is it going to be sunny tomorrow|what's the traffic like""".replace("\n", "|").split("|")

# How people open before the name.
LEADS = ["", "", "", "", "Hey", "Hey", "OK", "Okay", "Hi", "Yo", "Hello", "Alright", "So", "Um", "Please",
         "Good morning", "Thanks", "Listen"]

# Sounds like the name and is not.
CONFUSABLE_NAMES = """Dusty|Dusky|Betsy|Becky|Jesse|Jessie|Wesley|Leslie|Lesley|Dexter|Debbie|Daisy|Disney|Dennis|Derek
Denise|Destiny|Decker|Duffy|Ducky|Dicky|Tessie|Nessie|Husky|Whiskey|Risky|Pesky|Frisky|Patsy|Essie|Bessie|Rusty
Alexa|Siri|Cortana|Google|Jarvis|Buddy|Dude|Daddy|Danny|Teddy|Eddie|Freddy|Lenny|Desmond|Trotsky|Chomsky|Lewinsky
Tedesco|Francesca|Tesco|Nescafe|Deskjet|Discreet|Desi|Dekho|Dost|Desh|Deepika|Dashing|Disc key|Test key|Task""".replace("\n", "|").split("|")

# The dangerous ones: "the desk is messy" contains d-e-s-k-ih, in order.
DESK_SENTENCES = """the desk is messy|my desk is full|put it on the desk if you can|the desk in the corner|is the desk in the way
this desk is too small|clean your desk it's a mess|I left it on my desk in the office|a desk is all I need|the desk he bought is nice
the standing desk is great|we need a new desk in here|the help desk is closed|ask the front desk if they have it
the disk is full|insert the disk in the drive|it's a risky move|that was a pesky bug|a husky voice|pour me some whiskey
the sky is clear|it's dusky outside|the best key is missing|press the escape key|ask me later|ask him tomorrow|that task is done
his test is tomorrow|the rest is easy|let's keep going|it's basically done|the next key|desktop is frozen|check the desktop icon
describe it to me|the description is wrong|he's describing it|this guy is crazy|let's ski this weekend|the best skiing is there
guess who's here|yes he is|yes keep it|that's kind of nice|the deck is ready|send the deck in the morning|decks keep changing
the desks keep moving|two desks in a row|desperate times|despite everything|destination unknown|the test kit arrived""".replace("\n", "|").split("|")

CHATTER = """I'm a very happy person|I think we should leave around five|did you send that email yet|can you pass me the water
let me call you back in ten minutes|the meeting got moved to Thursday|I was talking to him yesterday about it
yeah that makes sense|no I don't think so|what do you want for dinner|we should order some food|it's a problem
have you seen my charger|where did you put the keys|I'll be there in five minutes|the build is failing again
just push it to main|the server is down|let me check the logs|open a pull request|it works on my machine
somebody is offering access to the service|I have no idea what that is|this is the last episode of the season
and in today's news|the prime minister said on Monday|welcome back to the channel|don't forget to subscribe
he scored in the final minute|it's raining again|I need to sleep|good night everyone|see you tomorrow|happy birthday
how was your day|it was okay nothing special|the traffic was terrible|I'm going to take a shower|turn left at the signal
did you lock the door|the delivery guy is here|put the kettle on|I can't find my phone|that movie was amazing
the price went up again|he's not answering|send me the location|we are running late|let's watch something|sounds good to me""".replace("\n", "|").split("|")

# Romanised for the English voices, Devanagari for the Hindi one. The room this
# runs in speaks both, and the old model fired on the second.
HINGLISH = """kya kar rahe ho|khana kha liya kya|chalo chalte hain|mujhe nahi pata|theek hai baad mein baat karte hain|dekho kya hua
dekh kya raha hai|das minute mein aata hoon|desh ki baat hai|dost ke saath ja raha hoon|abhi nahi yaar|kal milte hain|bahut accha laga
paani de do|darwaza band karo|kitne baje aana hai|gaadi nikalo|arre suno na|haan bolo|yeh kaisa hai|kuch nahi hua
iski kya zaroorat hai|uski baat mat karo|kiski gaadi hai yeh|desh ki haalat dekho|das ki do de do|iski wajah se der ho gayi
iska matlab kya hai|uske baad kya hua|jaise ki maine kaha|dost ki shaadi hai|bus ki ticket le lo|paise ki baat hai""".replace("\n", "|").split("|")
HINDI = """क्या कर रहे हो|खाना खा लिया क्या|चलो चलते हैं|मुझे नहीं पता|ठीक है बाद में बात करते हैं|देखो क्या हुआ|देख क्या रहा है
दस मिनट में आता हूँ|देश की बात है|दोस्त के साथ जा रहा हूँ|अभी नहीं यार|कल मिलते हैं|बहुत अच्छा लगा|पानी दे दो|दरवाज़ा बंद करो
कितने बजे आना है|गाड़ी निकालो|अरे सुनो ना|हाँ बोलो|यह कैसा है|कुछ नहीं हुआ|दसवीं की परीक्षा|इसकी वजह से|किसकी गाड़ी है|दिसंबर की छुट्टी""".replace("\n", "|").split("|")

# iski, uski, kiski, desh ki, das ki: the commonest words in the room are one
# sound away from the name, which is most of why Hindi used to wake it.
HINDI_CONFUSABLE = """इसकी क्या ज़रूरत है|उसकी बात मत करो|किसकी गाड़ी है यह|जिसकी मर्ज़ी हो वो करे|देश की हालत देखो|दस की दो दे दो
देश की बात है|उसकी वजह से देर हो गई|इसकी कीमत क्या है|डेस्क पर रख दो|डेस्क साफ़ कर दो|डिस्क भर गई है|यह रिस्की है|व्हिस्की ले आओ
बिस्किट दे दो|दोस्त की शादी है|बस की टिकट ले लो|केस की सुनवाई कल है|पैसे की बात है|वैसे कल क्या कर रहे हो|जैसे कि मैंने कहा
टेस्ट की तैयारी करो|देसी खाना अच्छा है|देसी घी डालो|देख कि क्या हुआ|इसकी|उसकी|किसकी|देश की|दस की|डेस्क""".replace("\n", "|").split("|")
HINDI_COMMANDS = """लाइट बंद करो|लाइट चालू करो|लाइट जला दो|लाइट ऑन करो|लाइट ऑफ कर दो|लाइट कम करो|टाइमर लगाओ|दस मिनट का टाइमर लगा दो
सात बजे का अलार्म लगाओ|मुझे सुबह जगा देना|समय क्या हुआ है|टाइम बताओ|आज मौसम कैसा है|गाना चलाओ|गाना बंद करो|सुनो|ज़रा सुनो|ये करो
वो कर दो|मदद करो|कल बारिश होगी क्या|एक जोक सुनाओ|आवाज़ कम करो|मुझे पानी पीने की याद दिलाना|रात का मोड लगा दो""".replace("\n", "|").split("|")
HINDI_LEADS = ["", "", "", "हे", "हे", "ओके", "अरे", "सुनो", "हैलो", "हाय"]

_DESKISH = re.compile(r"desk|dusk|disk|disc|desc", re.I)

with open("/usr/share/dict/words") as _f:
    WORDS = [w for w in (x.strip() for x in _f) if 3 <= len(w) <= 9 and w.islower() and not _DESKISH.search(w)]


def salad(rng):
    return " ".join(rng.choice(WORDS) for _ in range(rng.randint(3, 7)))


def positive(rng):
    """(text, where the name sits). 'end': utterance stops on the name. 'start': it opens with it."""
    name = rng.choice(["Desky", "Desky", "Desky", "Deskee"])
    r = rng.random()
    if r < .40:                                   # Desky, do this
        return f"{name}{rng.choice([', ', ' ', ' ', '... '])}{rng.choice(COMMANDS)}", "start"
    if r < .60:                                   # Hey Desky / Desky
        return f"{rng.choice(LEADS)} {name}".strip(), "end"
    if r < .88:                                   # Turn off the lights, Desky
        return f"{rng.choice(COMMANDS)}{rng.choice([', ', ' '])}{name}", "end"
    return f"{rng.choice(CHATTER)} {name}", "end"  # name after unrelated talk


def negative(rng):
    r = rng.random()
    if r < .22:
        return f"{rng.choice(CONFUSABLE_NAMES)}, {rng.choice(COMMANDS)}"
    if r < .32:
        return f"{rng.choice(LEADS)} {rng.choice(CONFUSABLE_NAMES)}".strip()
    if r < .54:
        return rng.choice(DESK_SENTENCES)
    if r < .68:
        return f"{rng.choice(LEADS)} {rng.choice(COMMANDS)}".strip()
    if r < .80:
        return rng.choice(CHATTER)
    if r < .86:
        return rng.choice(HINGLISH)
    return salad(rng)



def positive_hi(rng):
    name = rng.choice(["डेस्की", "डेस्की", "डैस्की"])
    r = rng.random()
    if r < .40:
        return f"{name}{rng.choice([', ', ' ', ' '])}{rng.choice(HINDI_COMMANDS)}", "start"
    if r < .60:
        return f"{rng.choice(HINDI_LEADS)} {name}".strip(), "end"
    if r < .88:
        return f"{rng.choice(HINDI_COMMANDS)}{rng.choice([', ', ' '])}{name}", "end"
    return f"{rng.choice(HINDI)} {name}", "end"


def negative_hi(rng):
    r = rng.random()
    if r < .5:
        return rng.choice(HINDI_CONFUSABLE)
    if r < .7:
        return f"{rng.choice(HINDI_LEADS)} {rng.choice(HINDI_COMMANDS)}".strip()
    return rng.choice(HINDI)


if __name__ == "__main__":
    rng = random.Random(0)
    for _ in range(10):
        print(positive(rng), "|", negative(rng))
    # A negative that contains the name would teach the model to ignore it.
    bad = [t for t in (negative(rng) for _ in range(50000)) if re.search(r"\bdesk(y|ee)\b", t, re.I)]
    assert not bad, bad[:5]
    bad = [t for t in (negative_hi(rng) for _ in range(5000)) if re.search("ड[ेै]स्की", t)]
    assert not bad, bad[:5]
    print(positive_hi(rng), "|", negative_hi(rng))
    print("ok", len(COMMANDS), "commands", len(WORDS), "words")
