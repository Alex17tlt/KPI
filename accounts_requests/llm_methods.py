from llm_base import *

def is_valid_request(input_text: str) -> bool:

    prompt = f"""Message: {input_text}
    Does this message represent a request to do something about an account ?
    Examples of potential requests are:
    FB - очень долго прогружается, надо заменить прокси на более бодрый
    JET MAGIC - Селфи
    Проблема с оплатой
    Пусть создадут пиксель по инструкции и назовут его
    
    Non-request examples:
    AdTrust сделают новый соц или не? (just a question)
    Какая-то лажа (just a comment)
    И напомните мне пж вообще какие у нас есть агенты и какие у них условия (also just a question)
    
    Return "yes" for a request and "no" in any other case.
    """

    response = call(
        model="deepseek/deepseek-v4.1-flash-1214",
        messages=prompt
    )

    return reply_is_yes(response)

