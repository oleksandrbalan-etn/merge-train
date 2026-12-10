package playground

import kotlin.test.Test
import kotlin.test.assertEquals

class GreetTest {
    @Test
    fun greet() {
        assertEquals("Ahoj, Pepo!", greet("Pepo"))
    }
}
