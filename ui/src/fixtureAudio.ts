/** Synthetic AAC-LC fixture; not browser audio encoding.
 * Generated with FFmpeg 7.1.5: -f lavfi -i sine=frequency=440:sample_rate=48000:duration=0.4 -ac 1 -c:a aac -b:a 32k -f adts
 * ADTS headers removed; packets 2..10 (zero-based), nine complete 1024-sample frames. */
const packets=[
  "ATbxivrGT+P6fr1xx51OJqaau5G/clqtKgf+G0vufHxmbd9/cD4zAZ9AGT4Az+4HxmMM/uAfxYBw",
  "AQQxikJdY57/4//i/8v9/83VzVVxz8dxmO/XdxuJVCKKJa9BjRRRRRRdwiiBRRIRVE/Wt0IKjqJw4A==",
  "AQYxkaKtEQdSrn/p/9f9v/b/N1dsrir24ynXUypklVAEhITFG2pQSEhISEhJw5sI7OlZrRtYUyppbo2veEBYLDOA",
  "AQQxkWTNEIdSrn+//1/n/9PudZEquO+F07nNJiVUANrbW3e8U9zbbBxL6MSPzTzz7DzTnnB4VBYI0UU4Hpl1X8fGeEM44A==",
  "APoxmOUNEIdSrn/X/6/z/+ntkktUa3c709dMlZJVQNbfvs3h2H3cg8qwPaXnnnrnu/vYAnzYlLweY8zFawEpDGQmjDaO",
  "AP4xrOiCRokDqWt/t/6fz/zq74UpF1VnjVjJGQFlH1hbdBvJcHrIm/prSB9UwZ8s/OasSJMAxZ6Y2DNYNWZFCiwMtQgwrZrbNc3j9PXfLg==",
  "AQYxkHRCSJ9EIdGIdCIdCIl+Pz/+H/l+/tbUyS/Ht46vZ2mJKy7oA2lkUVVJzzrHJXZxoooooooiKKIkRVIVVHo5z1JVHvUhtCuGVC8hOgVJxjK2Q60c",
  "AQgxrOiRVpRDohCvP4/9P+v+nsXdWvNOeNzU8O5MiZQGFGQokpkGUsXn8LbWRlBISEhISE08rt1qmEzOF5SlfYSlrJdGNh657V2YGz25HZnAXoFyBw==",
  "APwxrOUNEIdKIdEITv9P+n1/7cU0XnFcbq6PIopkywKiZvTN6Nr/S8nD/MBQNPPPPPPOpU86hOr1XNGo/qoEutAArOgc0POO0BOhJdHnVw=="
] as const;
export function fixtureTone():Uint8Array[]{
  return packets.map(packet=>Uint8Array.from(atob(packet),c=>c.charCodeAt(0)));
}
