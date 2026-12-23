# Records assets/nlp2sql-demo.gif, the demo of the README, with https://github.com/charmbracelet/vhs
#
# Before recording:
#   1. Install the published nlp2sql in a virtual environment, and activate it.
#   2. Start the sample database: cd docker && docker compose up -d --wait postgres
#   3. Set ANTHROPIC_API_KEY in the environment. Never write it in this file. For another
#      provider, set its key and DEMO_PROVIDER, such as DEMO_PROVIDER=openai.
#
# From the root of the repository: vhs assets/nlp2sql-demo.tape
#
# Each recording asks the provider one question. The right answer, with the sample data:
#   Laptop Pro 15" (Electronics, 1, 1299.99), Smartphone (Electronics, 1, 899.99),
#   Fitness Tracker (Sports, 2, 399.98), Wireless Headphones (Electronics, 1, 299.99),
#   Running Shoes (Sports, 2, 259.98).

Output assets/nlp2sql-demo.gif

Require python

Set Shell "bash"
Set Width 1200
Set Height 628
Set FontSize 20
Set Padding 28
Set WindowBar Colorful
Set WindowBarSize 44
Set Theme { "background": "#161b22", "foreground": "#e6edf3", "cursor": "#e6edf3", "red": "#ff7b72", "blue": "#a5d6ff", "cyan": "#79c0ff" }
Set TypingSpeed 28ms
Set WaitTimeout 60s

Env NLP2SQL_EMBEDDINGS_DIR "/tmp/nlp2sql-demo"

Hide
Type "cd assets && clear"
Enter
Show

Type "python nlp2sql_demo.py"
Enter
Wait+Screen /Question:/
Type "Top 5 products by revenue in completed orders, with category and units sold"
Sleep 300ms
Enter
Wait+Screen /Running Shoes/
Sleep 5s
